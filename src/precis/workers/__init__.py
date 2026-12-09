"""Background work: worker passes, scheduler cadences, and job executors.

Derived-queue core
-----------------------------
Derived artifact tables keep chunks missing ``bge-m3`` embeddings claimable
through outages without ``block_jobs``.

Each :class:`WorkerHandler` owns one ``(output_table, model)`` pair.
:meth:`claim_batch` uses ``FOR UPDATE OF c SKIP LOCKED``; pure :meth:`process`
feeds :meth:`write_ok`/:meth:`write_failed`.

Preprint upgrades retry oldest checks first; limiter refusals keep eligibility.

Pass taxonomy
-------------
* **Chunk passes** subclass :class:`WorkerHandler`.
* **Ref-passes** claim, compute and write over ``refs``. :mod:`.ref_lease`
  manages ``claimed_by``. See ``registry.py`` and ``docs/runbooks/news-ops.md``.
* **Executor passes** drain ``kind='job'`` rows (:mod:`.executors`).
  ``dispatch`` mints jobs for open todos with ``meta.executor``, passing
  parent ``prio`` down the DAG. See ``docs/runbooks/minter-ops.md``.

Rescue clocks breaker waits from first park and honors placement holds.
Terminal nodes settle their own rescue asks so dispatch can resume
(:mod:`.factory_rescue`).
Release digests hold nightly repairs until merge-back. Mirror fetches avoid receive hooks
(:mod:`.factory_git_mirror`).
Gripe intake bounds frozen reports (``precis-work-help``). Todo sweeps
recheck under lock; thread sweeps serialize provenance-checked decisions
on the target ref.

Halt policy (:mod:`.halt_policy`, :mod:`.halt_retry`) parks infra
failures and gives task-design failures one repair attempt. :mod:`.halt_recovery`
keeps the infra breaker and cohort probe. :mod:`.halt_heal` locks
cadence halt state when applying a supervisor verdict.

``run_loop`` rotates serially. Scheduler leases, the GPU lane
(``deploy/README.md``), and threaded heartbeats isolate slow handlers.
:mod:`.activity` stamps ref passes in ``host_heartbeat.meta.activity`` (Status **Now**).
On overdue DB waits, the watchdog exits nonzero, bypassing logs that
could stall restart (gr807861).
Overdue rescue pauses Claude claims. :mod:`.factory_rescue` explains dispatch refusals.
Gate placement withdraws stale dev images. Heartbeats expose both lock checksums.

:mod:`.local_services` re-admits resident jobs on exit or probe failure.
Separate process groups attribute measured load to reservations.

Job digests
-------------
:func:`run_loop` logs :class:`.runner.BatchResult` to ``worker_logs.payload``
(``precis logs --pass <name> --payload``). Counters use ``extra`` and blocked
claims set ``report_only``. Crashes retain ``payload.handler`` (gr328589).
Pass-dead tracks unpinned scheduler outcomes fleet-wide; model-free
cadences' lease claims count too.

Profiles + service registry
---------------------------
``--profile`` selects ``system`` (every node), ``agent`` (OAuth/MCP gateway
for ``job_claude_inproc`` and ``quota_check``) or ``all`` (union).
``registry.py`` owns the frozen :class:`~precis.workers.registry.ServiceSpec` entries.
``cli/worker.py`` uses ``service_names_for_profile()``; ``/env`` reads ``AgentIntrospect``.
:mod:`.quota_check` keeps recording quota when core freezes alert refs.

Run control — ``service_config`` is live, env is deploy-time only
-----------------------------------------------------------------
``service_config(host, service, prio, …)`` controls host placement
(``prio 0`` off, ``1..10`` claim weight). Registration is structural;
``run_loop`` resolves priority each cycle, so flips need no restart.
``PRECIS_*_ENABLED`` now seeds deploy-time rows only; INSERT-if-absent keeps
console overrides across redeploys. Missing rows default formerly gated
passes OFF and check ``ServiceSpec.capability_env`` so ``--profile all``
cannot enable ``job_claude_inproc`` without ``PRECIS_MCP_CONFIG``. Per-item
seeds remain for ``axis:<id>``/``topic:<slug>``. Same table controls in-pass
``concurrency`` (hard-capped for ``classify``) and expiring reserve mode,
checked inside heavy-executor claims.

:func:`.admission.admit` atomically reserves ``resource_slots`` (gr647996).
:mod:`.heartbeat` uses Darwin ``top`` footprint because ``ps`` RSS
overstates compressed VM memory. Snapshots: ``meta``, ``host_heartbeat_log``.
Cgroups lack service identity. Residents: ``census.resident``,
``PRECIS_CENSUS_EXEMPT``. Ship's job-owned PGID attributes descendant
memory to the gate's reservation (gr822654).

Scheduler cadences
------------------
``transcript_audit`` samples closed factory chains, dark by default;
:mod:`.transcript_audit`.

Recall regression scoring: :mod:`precis.workers.memory_recall`.
``skill_audit`` audits docs.
``memory_recall_harvest`` queues proposals, default-OFF; :mod:`.memory_recall_harvest`.

:mod:`.retention` reports before soft-deleting unused news. Durable read
stamps survive receipt expiry. Citation filtering precedes the cap.

``scheduler.py`` decentralizes recurring-work triggering — see its
docstring for the lease mechanism. ``CADENCES``: ``cron_tick`` (60s),
``watch_poll`` (1h), ``health_digest`` (1h), ``materialize`` (300s),
``draft_refresh_scan`` (~4h — stalest-section pick over
``meta.draft_refresh``-opted drafts (questless, or serving an active
quest), one bounded ``draft_refresh`` job/draft; clock = min
``created_at`` over live direct paragraphs), ``gripe_parents``
(300s — embedded gripes and asks share indexed duplicate checks,
``meta.dup_parents`` markers and ``meta.pipeline.claimed_at`` leases. Ask
grouping requires independent cause evidence;
``gripe_parents.py``), ``structural``/
``deep_review`` (dark-switched eligibility, fleet-wide — a wedged rotation on
one host can't starve a review), ``dream_agent``/``anki_sync``
(host-pinned + ``eligible()``-gated — a pinned cadence stalls while its
host is down; health_digest's staleness alarms are the backstop).

``gripe_triage`` closes same-cause duplicates and carries prior merged reports
into the live keeper.

Review tiers
------------
SQL watchdogs, reviewers and disk monitoring:

* ``nursery`` — SQL-only, every cycle, own docstring for the detector
  catalogue. ``critical`` categories (worker-restart, dead-worker,
  dispatch-stall, orphaned-coordinator, nas-denied, host-dark,
  embed-lane-stalled) page once via ``alerts.notify_critical_alert``.
  Alert mechanics (``raise_alert``/``resolve_stale_alerts``):
  ``docs/runbooks/alert-ops.md``.
* ``health_digest`` — hourly SQL watchdog. Ops guide:
  ``docs/runbooks/health-digest-ops.md``.
  ``alert_backlog_rot`` skips gripe-tracked alerts.
  Taproot edge silence is unhealthy only with chase-eligible work overdue
  beyond 6h: the check mirrors tracing/acquiring eligibility, canonical-hub
  exclusion and waiting backoff. Eligibility age starts at queue entry,
  genuine advance or backoff expiry; failed/unknown activity
  cannot erase it (gr346342).
  MCP silence checks include completed gaps to catch recovery between runs.
* ``disk_check`` — SQL-free, every node: ``shutil.disk_usage`` over
  ``PRECIS_DISK_WATCH_PATHS``, warn/critical alerts.
* ``structural`` (5h dedup)/``deep_review`` (144h) — opus reviewers via
  ``review.py``'s :class:`Reviewer` + ``run_review_pass`` driver (adding
  one is a ``Reviewer(...)`` instance). A failed dispatch writes a
  ``review-fail:<name>`` cooldown (backs off to ``min_interval_hours``
  instead of re-dispatching every tick); ``_is_silent_empty`` converts a
  $0/zero-tool-call/no-text "success" into a failure marker +
  ``review:empty:<name>`` alert. Reviewers pass explicit
  ``disallowed_tools`` (these passes never set an envelope, so it
  defaults permissive); ``dream_agent`` has its own tighter deny list
  (keeps ``put``+``tag`` — its hypothesis proposals write their own
  motivation/provenance edges server-side).

Notable pass mechanics
----------------------
* ``anki_sync`` runs every 6h03m and as an owner-bound on-demand job.
  Both use the per-account sync lock. The job needs a mirror-configured
  runner sharing the cadence's AnkiWeb failure backoff. A successful cadence
  clears only the deadline it saw at start, preserving newer failures.
* ``chunk_keywords`` embeds outside transactions (gr547587), logs time,
  RSS and per-queue progress, and commits foreground writes before the
  background scan can exhaust the deadline (gr808573).
* ``embed`` is manual-only (``--only embed``); the ``materialize`` cadence
  mints bounded ``embed_batch`` jobs (``PRECIS_MATERIALIZE_EMBED=0`` opts
  out) above ``PRECIS_EMBED_BACKLOG_HIGH``, or once the oldest pending
  chunk outwaits ``PRECIS_EMBED_BACKLOG_AGE_MINUTES``, and only when none
  are live — hysteresis coalesces churn into few large batches.
* Exponential ``fetch``/``chase`` backoff prevents ``ref_events`` floods.
  ``put(kind='paper')`` uses ``Store.pin_stub_for_fetch`` to override rank
  (``prio=1``) and allow one immediate retry (``oa_requeued``).
  ``stub_rank`` orders auto-discovered stubs. Zenodo concept records
  redirect metadata requests to the version records that serve PDFs.
* ``sweeper`` — own docstring for the claim-orphan sweep + ``unpark``
  phase; ``coordinator`` deliberately keeps it as its only crash recovery.
* ``reaper`` (:mod:`.reaper`, run inside the sweeper pass) — own
  docstring for the claim-registry epoch-arm reclaim (spine Layer 1). Its
  flip side: the worker's SIGTERM handler flips
  :func:`precis.liveness.request_drain`, polled by the streamed LLM
  client and OSS agent loop so an in-flight call aborts its partial
  before the SIGKILL that mints orphans;
  :func:`precis.liveness.drain_sleep`/
  :func:`precis.utils.http.external_retry` honor it too.
* ``conditions`` (:mod:`.conditions`, evaluated on ``health_digest``'s
  hourly lane) — own docstring for the probe catalogue (spine Layer 2).
  Its heal arm is :mod:`.bounded_heal` (attempts, exponential cooldown,
  cap, terminal latch, one cap-escalation gripe); the one whitelisted
  action is restart-once (``cap=1``), dark until
  ``PRECIS_RESTART_ONCE_ENABLED=1``. Fresh Linux heartbeats exclude inactive
  or disabled units from pass-dead, pass-wedged and heals; crashed enabled
  units and missing or stale observations retain log expectations.
  Pass-dead uses registry and axis identities because run-control rows can
  outlive retired passes.
* ``doctor_tick`` (spine Layer 3, :mod:`.job_types.doctor_tick`) — own
  docstring for the judgment-layer design. ``health_digest``'s
  degraded/daily push swaps in the doctor's body over a fresh report
  (:data:`.doctor_report.FRESH_WINDOW`), falling back to the template on
  staleness/absence/lookup failure; the morning brief carries one doctor
  line, same posture.
* ``corpus_reconcile`` (per-host ``pdf_locations`` presence ledger),
  ``paper_reconcile`` (standing dedup + hygiene heals), ``openalex_enrich``
  (abstract fill + card rebuild), and ``paper_meta_enrich`` (Crossref/
  OpenAlex author/entry_type/retraction re-resolve) each self-throttle via
  an ``app_state`` marker + single-runner advisory lock.
* ``orcid_enrich`` (tiers: :mod:`precis.utils.authors` docstring) — background
  ORCID identity tier: fetches unvisited ``kind='orcid'`` stubs,
  links held works, cross-checks each authored edge's paper DOI against
  the fresh record and verifies the matching ``paper_authors`` row
  (never rewrites the byline, gr732612). Self-throttles via
  ``app_state`` — the ``meta.fetched_at IS NULL`` claim predicate
  converges (no advisory lock).
* ``stub_rank`` — own docstring for the four-step S2-enrich/embed/rank/
  LLM-band pipeline; writes ``refs.prio`` (1=hottest..10=coldest), which
  ``fetch``'s claim query and the ``stubs``/``chase-queue`` backlog views
  sort on.
* ``paper_rank`` (console-gated, default-OFF) — own docstring.
* ``cast_audio`` narrates the two daily casts (morning ``reading`` brief,
  evening ``nidra`` meditation) via a produce→narrate→publish spine;
  compose runs as ``claude_inproc`` job_types on ``Tier.BIG`` (an
  unattended daily deliverable can't sit on the fail-closed OAuth quota
  lane). Failed renders back off exponentially. ``card_forge`` is the
  morning card work (leech ladder + new cloze mint, observe-first
  autonomy default).

Bibliography + classifiers (pointers)
-------------------------------------
``bib_parse`` builds ``paper_bib_entries`` (parse + DOI match), ``bib_mark``
extracts inline ``[N]`` usage into ``chunk_citations``, and ``bib_retag``
is the manual, corpus-mutating remediation for mis-typed bibliography
chunks — each module's docstring is the record. The chunk-tag cascade
lives in ``classify.py``; the generic axis runner in ``axis_pass.py``; the
paper→topic cascade in ``classify_topics.py``. Its full-taxonomy marker
covers every enabled worker subset (the admin CLI keeps full traversal, so a
following worker pass must not churn the same papers); subset-only markers
stay sensitive to enabled-set changes so new topics backfill.

Agentic dispatch
----------------
Reviewers, ``dream_agent``, and the executors route LLM work through the
switchable router (``utils/llm/``): ``dispatch(LlmRequest)`` over a
transport registry where ``claude -p`` (``utils/claude_agent.py``) is one
adapter among peers — backend, per-tier model, and placement chains are
live-switchable via ``app_settings``. When ``PRECIS_AGENT_CONTAINER`` is
set the same ``claude -p`` runs in a throwaway container
(:mod:`.executors.agent_container`), gated on a verified capability probe
and falling back in-process on infra failure.
"""

from precis.workers.base import (
    ArtifactStatus,
    ClaimedChunk,
    WorkerHandler,
)
from precis.workers.embed import EmbedHandler
from precis.workers.runner import (
    BatchResult,
    run_handler_once,
    run_loop,
)
from precis.workers.summarize import RakeLemmaHandler

__all__ = [
    "ArtifactStatus",
    "BatchResult",
    "ClaimedChunk",
    "EmbedHandler",
    "RakeLemmaHandler",
    "WorkerHandler",
    "run_handler_once",
    "run_loop",
]
