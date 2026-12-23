"""Lazy registration of jobs from installed worker providers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

#: Executor lanes that actually read ``JobTypeSpec.run`` / ``.dispatch`` /
#: ``.submit``+``.poll`` when they claim a job (see each module's own
#: guard: ``claude_inproc._run_one``'s ``spec.dispatch is not None`` /
#: hardcoded-name ``spec.run`` fallback, ``job_inproc._run_one``'s
#: ``spec.dispatch is None`` failure, ``ssh_node.run_ssh_node_pass``'s
#: ``submit``+``poll`` / ``dispatch`` gate, and ``coordinator``'s
#: ``spec.dispatch is None`` failure). ``claude_docker`` is deliberately
#: absent — ``run_claude_docker_pass`` claims ``sandbox_run`` rows and
#: calls the ``sandbox_run`` module's functions directly, keyed on
#: job_type name; it never reads any of these three fields, so a
#: job_type whose *only* compatible executor is ``claude_docker``
#: legitimately needs none of them set.
_DISPATCH_PROTOCOL_EXECUTORS: frozenset[str] = frozenset(
    {"claude_inproc", "job_inproc", "ssh_node", "coordinator"}
)


@dataclass(frozen=True)
class Reconcile:
    """A ``submit``/``poll`` job_type's answer to the mid-submit-crash
    question (gr708457): the reclaim found ``submit_started_at`` but no
    ``compute_handle``, so the prior worker generation died inside
    ``submit()`` — after the intent marker, before the handle persist.

    Bind launch evidence to the intent's ``submit_attempt`` and
    ``submit_host``. Factory run and land launches record the poll inputs
    before spawn, including the review HEAD, Devin test inventory or mirror
    tips as applicable. The detached shell records its PID and exit for that
    attempt. A missing file may precede the child's first write, and a
    released ship lock may follow a squash awaiting publication in the mirror.

    The reconciler returns exactly one of:

    * ``Reconcile(handle=<handle>)`` — the dead generation's launch is
      *provable* and its handle re-derivable; the job is re-adopted and
      resumes on ``poll``, the compute runs once.
    * ``Reconcile(launched=False)`` — the dead ``submit()`` provably
      never reached the launch; the row clears its marker and submits
      fresh, safely.
    * ``None`` — cannot tell. A claim-backed launch retains its intent
      and reservation and asks again on the next host watch. This also
      applies to a negative answer after a native spawn without a recorded
      start failure. The legacy executor reports an infrastructure failure
      on an unknown result (gr191673).
    """

    handle: Any = None
    launched: bool = True


@dataclass(frozen=True)
class JobTypeSpec:
    """Per-job-type declaration. Matches the module exports."""

    name: str
    params_schema: dict[str, Any]
    compatible_executors: frozenset[str]
    requires: frozenset[str]
    description: str
    #: ``None`` for job_types driven entirely through ``dispatch`` (or
    #: the detached ``submit``/``poll`` pair) — see the class-level
    #: ``__post_init__`` invariant for what "driven" requires.
    run: Callable[..., Any] | None = None
    #: Optional submit-time check. Signature ``(store, *,
    #: gripe_id, params) -> str | None``: return an error message
    #: when the submit can't actually be carried out, ``None``
    #: when OK. The MCP-side ``JobHandler.put`` surfaces non-None
    #: as ``BadInput`` under a generic fix-and-retry ``next=`` so the
    #: LLM gets an immediate rejection rather than a queued zombie
    #: job; the hook may instead RAISE ``BadInput`` itself — carrying
    #: its own ``next=`` — for a refusal the caller cannot fix
    #: (deployment env — gr549582), matching ``validate``'s contract.
    #: ``None`` here means "no extra validation beyond the static
    #: schema / executor / REQUIRES checks".
    validate_submit: Callable[..., str | None] | None = None
    #: The submit validator reads todos through their core gate. Unported
    #: validators remain refused by the core plan tick before invocation.
    validate_submit_core_ready: bool = False
    #: Optional submit-time semantic check, ``validate(store, params)``
    #: (gr511724). ``JobHandler.put`` calls it right after the static
    #: ``params_schema`` check; the hook raises ``BadInput`` — with its
    #: own ``next=``/``options=`` — when the params type-check but
    #: cannot run (an unknown taxon, a retired subject ref), so the
    #: submit is refused instead of landing as a queued job that fails
    #: the same check at dispatch. Distinct from ``validate_submit``:
    #: it takes no link target and *raises* rather than returning a
    #: message, so the refusal carries the check's own recovery hint.
    #: ``None``: no semantic gate beyond the schema.
    validate: Callable[..., None] | None = None
    #: Optional PURE params check, ``refuse_params(params)``: no store, no
    #: connection, the params alone. ``JobHandler.put`` calls it first, on
    #: both doors (a copied database and the old layout), before the copied
    #: door's refusal of store-backed ``validate``/``validate_submit``
    #: hooks; it raises ``BadInput`` with its own ``next=``. A check that
    #: needs the store belongs in ``validate`` instead (gr8889465).
    refuse_params: Callable[[dict[str, Any]], None] | None = None
    #: Optional per-job dispatcher. When set, the executor
    #: (``claude_inproc._run_one`` / ``coordinator._run_one``) calls
    #: ``dispatch(ctx, spec)`` instead of going through the built-in
    #: ``if/elif`` switch. ``ctx`` is a
    #: :class:`precis.workers.executors._context.DispatchContext`
    #: carrying the store handle, ref_id, meta dict, and the
    #: closures over status / chunk / failure / meta helpers that
    #: the executor exposes — plugins use these instead of
    #: importing executor internals. Built-in job_types
    #: (fix_gripe, plan_tick) leave this ``None`` and the
    #: executor falls back to its in-tree dispatchers.
    #:
    #: Coordinator dispatchers MUST return a ``Done`` or ``Yield``
    #: (``precis.workers.executors._yield``); the coordinator persists
    #: that return (terminal status + summary, or checkpoint + wake
    #: condition). A resumed slice reads its prior checkpoint from
    #: ``ctx.meta['coordinator_state']``. Annotated loosely because the
    #: in-tree built-ins return ``None``.
    dispatch: Callable[..., Any] | None = None
    #: Optional DETACHED dispatch pair (the detached submit/poll
    #: protocol, gr187627) — the
    #: ``ssh_node`` executor's non-blocking protocol. When BOTH ``submit``
    #: and ``poll`` are set, ``ssh_node`` prefers them over ``dispatch``:
    #:
    #: * ``submit(ctx, spec) -> handle`` launches the compute DETACHED
    #:   (the plugin owns HOW — ``nohup``, ``docker run -d``, ``sbatch``,
    #:   …) and returns a JSON-serializable handle (typically a str/dict
    #:   naming the remote process/container/job). It must return quickly
    #:   — the whole point is the claiming worker's pass rotation never
    #:   blocks on the run. ``submit`` must NOT call ``ctx.set_status`` —
    #:   the job stays ``STATUS:running`` (already set by the claim) until
    #:   ``poll`` drives it terminal.
    #: * ``poll(ctx, handle) -> bool`` is called once per ``ssh_node`` pass
    #:   for every in-flight handle THIS host submitted (the handle is
    #:   round-tripped through ``meta.compute_handle``). Returns ``True``
    #:   once it has driven the job to a terminal ``STATUS`` via
    #:   ``ctx.set_status`` / ``ctx.record_failure`` (the executor does
    #:   nothing further); ``False`` while still running (the executor
    #:   renews the lease and polls again next pass — ``poll`` itself
    #:   should NOT touch the lease).
    #:
    #: A plugin that hasn't migrated (only ``dispatch`` set) keeps working
    #: — ``ssh_node`` falls back to the legacy blocking call, logging a
    #: deprecation warning naming gr187627 (the multi-hour block starves
    #: the claiming worker's whole pass rotation, which is exactly what
    #: this protocol exists to fix).
    submit: Callable[..., Any] | None = None
    poll: Callable[..., Any] | None = None
    #: Optional mid-submit-crash reconciler, ``reconcile(ctx) ->
    #: Reconcile | None`` — called by ``ssh_node`` on a reclaimed
    #: ``STATUS:running`` row carrying ``meta.submit_started_at`` but no
    #: ``meta.compute_handle``: the prior worker generation died inside
    #: ``submit()`` — after the intent marker committed, before the handle
    #: persisted (gr708457). The reconciler's own launch evidence answers:
    #: ``Reconcile(handle=<handle>)`` re-adopts the provable compute,
    #: ``Reconcile(launched=False)`` clears the marker and resubmits
    #: safely, ``None`` keeps the loud gr191673 infrastructure failure.
    #: ``None`` here means the job_type has no reconcile surface — the
    #: fail-loud default stands.
    reconcile: Callable[..., Any] | None = None
    #: Optional wall-clock kill hook — a detached submit/poll job_type has
    #: no termination path once the sweeper's own wall-clock retirement
    #: excludes its executor: ``ssh_node``'s ``_poll_one``
    #: renews the lease forever while ``poll`` returns falsy, so a run
    #: that never self-terminates would poll indefinitely. When
    #: ``_poll_one`` finds ``meta.deadline`` in the past, it calls
    #: ``kill(ctx, handle)`` (if the job_type declares one) BEFORE
    #: terminalizing the row ``STATUS:failed`` — the plugin's chance to
    #: cancel the remote compute (ssh + kill a PID, cancel a Slurm job,
    #: …) so the wall-clock kill isn't purely a DB-side fiction. Optional:
    #: a job_type with no ``kill`` still gets terminalized on schedule,
    #: it just can't proactively stop the remote side (mirrors
    #: ``claude_docker``'s ``_terminate``, which always CAN kill because
    #: it owns the container directly).
    kill: Callable[..., Any] | None = None
    #: Optional extra ``refs.meta`` stamps the executor merges into the
    #: wall-deadline kill's own write (``ssh_node``'s ``swept:wall-timeout``
    #: path, in the same transaction) — the job_type's distinct timed-out
    #: verdict, riding the executor's ``failure_class="timeout"`` +
    #: ``error``. ``spec.kill`` cannot stamp these itself: its
    #: ``ctx.set_meta`` opens a second connection that would block on the
    #: row lock the deadline path already holds. ``land_slice`` uses this
    #: to mark the kill attempt-free and cap the re-land lane
    #: (``land_again_cap``): the ship may already have merged, so the plan
    #: tick parks the slice at the "land again (no builder)" ask rather
    #: than auto re-landing a possibly half-landed branch (gr647914).
    deadline_kill_meta: dict[str, Any] | None = None
    #: Optional post-terminal scratch reap, ``reap(ctx, handle)``. ``kill``
    #: runs BEFORE the row is terminalized, so a kill that also deleted the
    #: compute dir would destroy it before ``meta.finished_at`` / ``wall_s``
    #: / ``node`` landed (gr496403). ``ssh_node`` calls ``reap`` after the
    #: terminal ``STATUS:failed`` write; the hook deletes only once it sees
    #: the stamp.
    reap: Callable[..., Any] | None = None
    #: Optional job-type runtime cap for ``ssh_node``'s legacy blocking
    #: dispatch. Read on the claiming host (the same process that runs
    #: ``dispatch``) so a type's configured internal timeout cannot exceed
    #: the outer runner's bound or the initial lease.
    wall_seconds: Callable[[], float] | None = None
    #: Optional ``service_config`` *placement* pin (gr506045, Reto ruling
    #: 2026-10-23). When set, a host-scoped ``service_config`` row for this
    #: service with ``prio > 0`` pins the job type's claims to that host:
    #: ``claim_executor_jobs`` skips the row on every other host, so the
    #: job waits ``STATUS:queued`` (never fails) while its host is down.
    #: The identity is the *heartbeat* host (``reserve_host()`` /
    #: ``lease_host`` — the same key ``service_config.host`` rows are
    #: written under), deliberately distinct from the ``PRECIS_NODE``
    #: ``target_node`` capability-lane pin, whose "pin goes stale → reap
    #: as infra" lifecycle does not apply here. Several enabled host rows
    #: pin to the whole set; zero host-scoped enabled rows (a dark
    #: service or only a ``'*'`` row) means no pin — host-agnostic.
    service_pin: str | None = None
    #: Optional dispatch-time coalescing (gr506771). When ``True``, the
    #: dispatch pass refuses to mint a second job of this type while a
    #: non-terminal one (``queued`` / ``running`` / ``waiting_*``)
    #: already exists fleet-wide — a recurring tick whose earlier job is
    #: still pending is *skipped* (the spawned todo is closed with
    #: ``meta.skipped='previous pending'``) instead of enqueueing a
    #: duplicate that would re-run over the same state. For job types
    #: whose runs are whole-graph passes where a second concurrent run
    #: adds nothing.
    dedupe_pending: bool = False
    #: Optional factory-console row for the job type, a
    #: :class:`precis.workers.registry.ServiceSpec`. A built-in job type
    #: has its row in ``registry.SERVICES``; a plugin's rides here so it
    #: has the same label, ``uses_model``, ``cost_sources`` and
    #: ``doc_skill`` the console and the per-service cost lines read.
    #: ``registry`` merges it into ``SERVICES`` / ``SERVICES_BY_NAME``
    #: when the plugin is installed; the row's ``name`` must equal this
    #: spec's ``name`` and its ``kind`` be ``ServiceKind.JOB``, else the
    #: row is skipped with a warning (the job type still runs).
    service: Any | None = None
    #: Optional post-failure hook, ``on_failed(ctx)``, invoked once by
    #: ``job_inproc`` after a job ends ``STATUS:failed`` *through the
    #: dispatch path* (a ``record_failure`` the dispatcher called itself,
    #: or an exception out of ``dispatch``). NOT called on lease-loss
    #: (the row belongs to the new claimant) or on the
    #: ``poison_guard``/sweeper terminal paths, which never reach
    #: dispatch — a crash-looping job must not side-effect here. The
    #: hook owns whatever bounded recovery the job_type wants; keep it
    #: cheap (it runs inside the claiming pass) and never raise.
    on_failed: Callable[[Any], None] | None = None
    #: Optional params-conditional capability hook,
    #: ``conditional_requires(params) -> frozenset[str]``. Folded into
    #: ``job_type_requires`` — the check-only CLAIM-time capability gate
    #: (``claim_executor_jobs(check_job_type_requires=…)`` /
    #: ``_coordinator_capability_ok``), NOT the submit-time
    #: ``requires - EXECUTOR_PROVIDES`` check: its tokens name a *host*
    #: capability advertised through ``resource_slots`` (the heartbeat's
    #: probes), not an executor's static PROVIDES. Use when only some
    #: param shapes need a host capability — ``paper_pull``'s
    #: ``upload_sha`` leg needs ``upload_staging`` on the claiming host;
    #: its ``url`` leg needs nothing (gr537770).
    conditional_requires: Callable[[dict[str, Any]], frozenset[str]] | None = None
    #: Optional queue TTL in seconds (gr506771). A job of this type
    #: still ``STATUS:queued`` past it is *cancelled* by the sweeper with
    #: a reason — a run whose input has rotted (a whole-graph pass
    #: re-scanning state from hours ago) is worse than a skipped tick.
    #: ``None`` (default): queued jobs wait indefinitely, as before.
    queue_ttl_s: int | None = None
    #: Stateless live-scan exemption from ``queue_ttl_s`` (Reto ruling
    #: 2026-10-23, gr508975 option (a)) — the explicit, named set of job
    #: types the sweeper's overqueued reap never touches. A type whose
    #: claim-time work scans live graph state has no enqueued input that
    #: rots while it waits, and ``dedupe_pending`` already bounds its
    #: backlog to one, so cancelling it past a TTL only starves the
    #: cadence. Declared *instead of* ``queue_ttl_s`` — ``__post_init__``
    #: refuses both together, so re-arming a TTL on an exempt type is a
    #: reviewed flag removal here, not silent drift. Setting this on a
    #: type whose enqueued input DOES rot is a correctness bug, not a
    #: tuning choice.
    queue_ttl_exempt: bool = False
    #: Optional idempotent ``release(ctx, handle)`` for leases/grants, not
    #: process signals or scratch deletion. ssh_node calls it after a
    #: poison failure or operator/deadline terminalization even when
    #: process identity cannot authorize ``kill``.
    release: Callable[..., Any] | None = None
    #: Optional host sweep, ``tidy(store, node)``. ``ssh_node`` calls it once
    #: per watch pass, at the end, under the host's watch lock: one worker at
    #: a time per host, after every in-flight job was polled and none beside
    #: it. For work that belongs to no job in hand — ``run_slice`` saves and
    #: drops the attempt folders of ended jobs there. A hook that raises is
    #: logged and never breaks the pass; it is not called on a tick whose
    #: watch lock another worker holds. The hook throttles itself.
    tidy: Callable[..., Any] | None = None
    #: Optional model the job_type loads when ``params.model`` is omitted
    #: (td655172) — the dispatch fallback and footprint admission share
    #: this one definition, so an implicit default never bypasses VRAM
    #: admission or model affinity (:func:`precis.workers.footprint_
    #: admission.effective_model` resolves it). ``struct_relax`` →
    #: ``"mace_mp"``, matching its ``params.get("model") or "mace_mp"``
    #: dispatch fallback exactly.
    default_model: str | None = None
    #: Optional executor ``put`` resolves when the caller omits
    #: ``executor=`` (gr592838). Must sit inside
    #: ``compatible_executors`` (``__post_init__`` enforces) — it only
    #: overrides the fleet-wide ``DEFAULT_EXECUTOR`` preference, never
    #: widens the set. ``draft_export`` declares ``"job_inproc"``: a
    #: deterministic LaTeX→PDF run needs no LLM lane, so ordinary puts
    #: (and the web export button) route off ``claude_inproc``.
    #: ``None`` (default) keeps the old pick: ``DEFAULT_EXECUTOR`` when
    #: compatible, else the first compatible executor sorted.
    default_executor: str | None = None

    def __post_init__(self) -> None:
        """Enforce "the executor has something to call".

        A job_type compatible with one of the dispatch-protocol
        executors (:data:`_DISPATCH_PROTOCOL_EXECUTORS`) must set
        ``run``, ``dispatch``, or the detached ``submit``+``poll``
        pair — otherwise every one of those executors fails the job
        at claim time with "no dispatch()" / "has no submit/poll or
        dispatch" (see their own guards). Catching that here, at
        registration time, turns a landmine that only detonates once a
        job of that type is actually claimed into an immediate,
        traceback-at-import error. ``claude_docker``-only job_types
        (``sandbox_run``) are exempt — that executor bypasses this
        protocol entirely.

        ``submit``/``poll`` are also required to travel together: a
        lone one of the pair satisfies neither ``ssh_node``'s ``if
        spec.submit is not None and spec.poll is not None`` detached
        gate nor its legacy ``dispatch`` fallback, so it would silently
        fall through to "no submit/poll or dispatch" too — just less
        obviously than an outright missing pair.
        """
        if self.default_executor is not None and (
            self.default_executor not in self.compatible_executors
        ):
            raise ValueError(
                f"job_type {self.name!r}: default_executor "
                f"{self.default_executor!r} is not in compatible_executors "
                f"({sorted(self.compatible_executors)})"
            )
        if self.queue_ttl_exempt and self.queue_ttl_s is not None:
            raise ValueError(
                f"job_type {self.name!r}: queue_ttl_exempt and queue_ttl_s "
                "are mutually exclusive — an exempt type declares no TTL "
                "(gr508975)"
            )
        if (self.submit is None) != (self.poll is None):
            raise ValueError(
                f"job_type {self.name!r}: submit and poll must be set together "
                "(ssh_node's detached protocol requires both or neither)"
            )
        has_dispatchable = (
            self.run is not None
            or self.dispatch is not None
            or (self.submit is not None and self.poll is not None)
        )
        if not has_dispatchable and (
            self.compatible_executors & _DISPATCH_PROTOCOL_EXECUTORS
        ):
            raise ValueError(
                f"job_type {self.name!r}: compatible with a dispatch-protocol "
                f"executor ({sorted(self.compatible_executors)}) but sets none "
                "of run / dispatch / submit+poll"
            )


JOB_TYPE_PLUGIN_GROUP = "precis.job_types"


def defer_on_pause(ctx: Any, result: Any, *, label: str) -> bool:
    """Park the job on a window-scoped LLM pause instead of failing it
    (gr482938 — the plugin-dispatch analog of a coordinator ``Yield``).

    Call this first on any ``route()`` result (or ``DispatchError``)
    before falling into the ``record_failure`` path: a ``paused`` result
    — a breaker trip (claude quota taper / dollar cap), a
    quota-exhaustion notice, a saturated local slot — is a
    wait-for-window, not a defect. ``ctx.defer`` parks the SAME job as
    ``STATUS:waiting_time`` until the router's ``retry_at`` (the parsed
    window reset, else the executor's default backoff), so the work is
    retried when the window reopens instead of landing as a failed job
    that trips the all-failing watchdog.

    Returns ``True`` when the job parked — the dispatcher must then
    return with no terminal status (the finalize pass leaves a parked
    job alone). ``False`` on a non-pause result, when the ctx carries no
    ``defer`` surface, or once the job has already parked
    ``_common.MAX_PAUSE_PARKS`` times — the caller then handles
    ``result.error`` normally, so a never-lifting pause still fails.

    A pre-flight MCP-gate refusal (``mcp_not_ready`` — the
    ``_claude_subprocess`` readiness gate failed closed and the pass
    never started) is the same wait-for-window (gr657599).

    A ``timed_out`` result is deliberately NOT a park: it is
    ``paused=True`` too, but nothing rolls off — re-running the
    identical call re-burns the same wall-clock ceiling (quest_tick's
    ``pause_kind == "timeout"`` ruling), so it keeps failing.
    """
    if getattr(result, "timed_out", False):
        return False
    mcp_wait = getattr(result, "mcp_not_ready", False)
    if not getattr(result, "paused", False) and not mcp_wait:
        return False
    defer = getattr(ctx, "defer", None)
    if defer is None:
        return False
    wake_at = getattr(result, "retry_at", None)
    when = wake_at.isoformat() if wake_at is not None else "the default backoff"
    err = getattr(result, "error", None) or ("mcp not ready" if mcp_wait else "paused")
    return bool(
        defer(
            wake_at,
            f"{label}: LLM dispatch paused (window-scoped) — {err}; "
            f"re-queued at {when} or on /budget resume",
        )
    )


#: Name → spec. Populated lazily on first access so the import
#: graph stays cheap for the MCP server.
_REGISTRY: dict[str, JobTypeSpec] = {}

#: Cached plugin discovery. Populated on first call to
#: ``_discover_job_type_plugins``; entry-point loads only happen
#: once per worker process unless ``_reset_plugin_cache`` is
#: called (used by tests).
_PLUGIN_SPECS: dict[str, JobTypeSpec] | None = None
#: True while the entry points load: a plugin that imports the service
#: registry meanwhile must not start a second discovery of itself.
_DISCOVERING = False
#: Whether the last discovery lost a plugin to a load error, and how many
#: discoveries have run: see :func:`_get_plugin_specs`.
_LAST_DISCOVERY_FAILED = False
_DISCOVERY_ATTEMPTS = 0
_MAX_DISCOVERY_ATTEMPTS = 3


def _plugin_discovery_final() -> bool:
    """Whether the plugin specs are settled (cached) rather than pending."""
    return _PLUGIN_SPECS is not None


def _entry_points(group: str) -> list[Any]:
    """Indirection wrapper around ``importlib.metadata.entry_points``.

    Lets tests patch this function to inject fake entry points
    without setting up a real wheel install. Mirrors the pattern
    used in :mod:`precis.dispatch._entry_points`.
    """
    from importlib.metadata import entry_points

    return list(entry_points(group=group))


def _discover_job_type_plugins() -> dict[str, JobTypeSpec]:
    """Load JobTypeSpecs declared by third-party packages.

    Each entry under the ``precis.job_types`` group resolves to
    either a :class:`JobTypeSpec` instance directly or a
    zero-argument factory that produces one.

    Failure semantics match :func:`precis.dispatch._load_plugins`:
    every ``Exception`` raised during load is caught and logged.
    One broken plugin must not brick the worker.
    """
    global _LAST_DISCOVERY_FAILED
    _LAST_DISCOVERY_FAILED = False
    from precis.workers.registry import SERVICES

    reserved = {service.name for service in SERVICES}
    duplicates: set[str] = set()
    out: dict[str, JobTypeSpec] = {}
    try:
        eps = _entry_points(JOB_TYPE_PLUGIN_GROUP)
    except Exception as exc:  # defensive — importlib surface is stable
        log.warning("precis.job_types discovery failed: %s", exc)
        return out

    for ep in eps:
        name = getattr(ep, "name", "<unknown>")
        try:
            obj = ep.load()
        except Exception as exc:
            log.warning(
                "precis.job_types plugin %r failed to load (%s): %s",
                name,
                type(exc).__name__,
                exc,
            )
            _LAST_DISCOVERY_FAILED = True
            continue

        # Accept either a JobTypeSpec instance or a callable that
        # produces one (factory pattern, mirrors how plugin
        # packages can defer heavy imports).
        try:
            if isinstance(obj, JobTypeSpec):
                spec = obj
            elif callable(obj):
                spec = obj()
            else:
                log.warning(
                    "precis.job_types plugin %r did not produce a JobTypeSpec "
                    "(got %s); skipping",
                    name,
                    type(obj).__name__,
                )
                continue
        except Exception as exc:
            log.warning(
                "precis.job_types plugin %r factory raised %s: %s",
                name,
                type(exc).__name__,
                exc,
            )
            _LAST_DISCOVERY_FAILED = True
            continue

        if not isinstance(spec, JobTypeSpec):
            log.warning(
                "precis.job_types plugin %r factory returned %s, "
                "not JobTypeSpec; skipping",
                name,
                type(spec).__name__,
            )
            continue

        if spec.name in reserved:
            log.warning("job type %r conflicts with a worker service", spec.name)
            continue
        if spec.name in out or spec.name in duplicates:
            duplicates.add(spec.name)
            out.pop(spec.name, None)
            log.warning("multiple providers for job type %r, disabling it", spec.name)
            continue

        out[spec.name] = spec
    return out


def _get_plugin_specs() -> dict[str, JobTypeSpec]:
    """Return the cached plugin discovery, populating on first call."""
    global _PLUGIN_SPECS, _DISCOVERING, _DISCOVERY_ATTEMPTS
    if _PLUGIN_SPECS is None:
        if _DISCOVERING:
            # a plugin module being loaded imported the service registry,
            # which asks for the specs: answer empty, the rows are published
            # when the discovery that loads that plugin completes
            return {}
        _DISCOVERING = True
        try:
            found = _discover_job_type_plugins()
        finally:
            _DISCOVERING = False
        _DISCOVERY_ATTEMPTS += 1
        # A plugin that failed to load is not the final answer: the next ask
        # retries (a load can fail only because a module it imports was half
        # initialised when the entry points were read). After
        # ``_MAX_DISCOVERY_ATTEMPTS`` the partial answer is kept.
        if not _LAST_DISCOVERY_FAILED or _DISCOVERY_ATTEMPTS >= _MAX_DISCOVERY_ATTEMPTS:
            _PLUGIN_SPECS = found
        _publish_service_rows(found)
        return found
    return _PLUGIN_SPECS


def _publish_service_rows(specs: dict[str, JobTypeSpec]) -> None:
    """Hand the plugins' service rows to the registry (its import may be the
    first, or may have happened before the plugins loaded)."""
    from precis.workers.registry import merge_plugin_service_rows

    merge_plugin_service_rows(specs)


def _reset_plugin_cache() -> None:
    """Drop the plugin-discovery cache. Used by tests; not public."""
    global _PLUGIN_SPECS, _DISCOVERY_ATTEMPTS
    _PLUGIN_SPECS = None
    _DISCOVERY_ATTEMPTS = 0


def get_job_type(name: str) -> JobTypeSpec | None:
    """Resolve a registered type or the installed provider."""
    return _REGISTRY.get(name) or _get_plugin_specs().get(name)


def is_registered_job_type(name: str) -> bool:
    """Test registration without dispatching work."""
    return get_job_type(name) is not None


def known_job_types() -> list[str]:
    """Installed jobs in stable order."""
    return sorted(_get_plugin_specs())


__all__ = [
    "JOB_TYPE_PLUGIN_GROUP",
    "JobTypeSpec",
    "Reconcile",
    "_reset_plugin_cache",
    "defer_on_pause",
    "get_job_type",
    "is_registered_job_type",
    "known_job_types",
]
