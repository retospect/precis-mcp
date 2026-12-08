"""claude_inproc executor — claim a job and dispatch to its job_type.

Sibling-worker shape: no ``WorkerHandler`` subclass,
just a ``run_claude_inproc_pass`` function the CLI registers as a
``RefPass``. Each pass:

1. Claim ``kind='job'`` rows whose ``meta.executor`` is
   ``'claude_inproc'``, tagged ``STATUS:queued`` (or whose
   lease has expired), not yet terminal — one at a time, only when
   a pool slot is free to start the job (the rolling pool,
   gr551639).
2. For each claimed job: tag ``STATUS:running``, look up the
   ``job_type`` in the registry, invoke ``run(...)``, write the
   resulting summary + gripe comment chunks, transition status.
3. Failures are recorded as ``STATUS:failed`` + a ``job_event``
   chunk; the linked gripe (if any) rolls back to ``STATUS:open``.

Concurrency: ``FOR UPDATE OF r SKIP LOCKED`` on the claim so
multiple workers don't double-process. v1 ships only one runner
on one host, but the lock keeps us honest.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait,
)
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content
from psycopg import Connection
from psycopg.errors import UniqueViolation

from precis import jobapi, jobrun
from precis.jobrows import held as jobrow_held
from precis.jobrows import lease as jobrow_lease
from precis.liveness import drain_requested
from precis.quest import review_guard
from precis.todocore import read as todocore_read
from precis.todorows import activity as todorow_activity
from precis.todorows import body as todorow_body
from precis.todorows import data as todorow_data
from precis.todorows import identity as todorow_identity
from precis.todorows import tree as todorow_tree
from precis.utils import job_footprint
from precis.utils.env import env_float
from precis.workers import run_state
from precis.workers.executors import EXECUTOR_PROVIDES
from precis.workers.executors._common import (
    CANCELLED as _CANCELLED,
)
from precis.workers.executors._common import (
    FAILED as _FAILED,
)
from precis.workers.executors._common import (
    JOB_EVENT_KIND as _JOB_EVENT_KIND,
)
from precis.workers.executors._common import (
    JOB_SUMMARY_KIND as _JOB_SUMMARY_KIND,
)
from precis.workers.executors._common import (
    RUNNING as _RUNNING,
)
from precis.workers.executors._common import (
    SUCCEEDED as _SUCCEEDED,
)
from precis.workers.executors._common import (
    TERMINAL as _TERMINAL,
)
from precis.workers.executors._common import (
    WAITING as _WAITING,
)
from precis.workers.executors._common import (
    _error_meta,
    claim_executor_jobs,
)
from precis.workers.executors._common import (
    append_chunk as _append_chunk,
)
from precis.workers.executors._common import (
    classify_transient_backoff_hours as _classify_transient_backoff_hours,
)
from precis.workers.executors._common import (
    current_status as _current_status,
)
from precis.workers.executors._common import (
    is_cancel_requested as _is_cancel_requested,
)
from precis.workers.executors._common import (
    park_job_until as _park_job_until,
)
from precis.workers.executors._common import (
    poison_guard as _poison_guard,
)
from precis.workers.executors._common import (
    record_failure as _record_failure,
)
from precis.workers.executors._common import (
    renew_lease_if_mine as _renew_lease_if_mine,
)
from precis.workers.executors._common import (
    set_meta as _set_meta,
)
from precis.workers.executors._common import (
    set_status as _set_status,
)
from precis.workers.job_types import get_job_type, known_job_types
from precis.workers.runner import rescue_due

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.workers.executors._context import DispatchContext

log = logging.getLogger(__name__)


_EXECUTOR_NAME = "claude_inproc"

# Chunk kind specific to this executor's gripe-comment timeline.
_GRIPE_COMMENT_KIND = "gripe_comment"

# The error text mirrored into ``refs.meta.error`` for the hand-rolled
# dispatch arms below (``_run_plan_tick``'s exception branch,
# ``_run_doctor_tick``'s exception branch, and its non-zero-exit branch
# — gr338602 item 3c: the exception branch didn't stamp this until it
# was found to be the odd one out) goes through ``_common._error_meta``
# — the same head+tail breadcrumb ``record_failure`` stamps (gr635381).
# The full text always lands in the ``job_event``/``job_result`` chunk
# either way; this is just a bounded copy so ops digests that only read
# ``meta`` aren't left with an empty error field (gr338335).


# ── Claim ─────────────────────────────────────────────────────────


def _claim_jobs(
    conn: Connection, *, limit: int
) -> list[tuple[int, str, dict[str, Any]]]:
    """Lock up to ``limit`` claimable claude_inproc jobs.

    ``reclaim_stale_running=True`` (the lease-epoch reclaim arm): the
    dispatch runs entirely in-process (a ``claude -p`` subprocess this
    worker owns), so a worker restart mid-tick means the compute is
    genuinely dead — same "worker death = compute death" assumption
    ``ssh_node`` was written under. Before this, a bounced worker's
    plan_tick/fix_gripe job sat ``STATUS:running`` for the full 90-min
    lease before anything reclaimed it (the "bounce wedge", gr187627's
    generalization). The epoch arm now reclaims it on the FIRST post-
    restart claim pass, no matter which host restarts; the expiry arm
    still covers a same-generation hang.
    """
    return claim_executor_jobs(
        conn,
        executor=_EXECUTOR_NAME,
        limit=limit,
        reclaim_stale_running=True,
        reclaim_counts_toward_limit=True,
    )


def _linked_gripe_id(store: Store, job_ref_id: int) -> int | None:
    """Find the gripe this job links to via ``rel='fixes'``."""
    links = store.links_for(job_ref_id, direction="out")
    fixes = [l for l in links if l.relation == "fixes"]
    if not fixes:
        return None
    endpoints = store.fetch_refs_by_ids({l.dst_ref_id for l in fixes})
    for link in fixes:
        target = endpoints.get(link.dst_ref_id)
        if target is not None and target.kind == "gripe":
            return int(target.id)
    return None


# ── Pass entry point ──────────────────────────────────────────────


def _inproc_concurrency() -> int:
    """How many claimed jobs to run **in parallel** within one pass.

    Each tick is a blocking ``claude -p`` subprocess (releases the GIL),
    so a small thread pool gives real parallelism and drains the queue
    faster. Default 1 (sequential — the historical behaviour); raise via
    ``PRECIS_INPROC_CONCURRENCY`` on a beefy worker. Clamped to [1, 16].
    Spend scales with concurrency: each tick is still bounded by the
    per-tick cost cap in ``call_claude_agent`` / the daily ceiling, so
    this knob trades parallelism for burn-rate, not for cost safety."""
    try:
        n = int(os.environ.get("PRECIS_INPROC_CONCURRENCY", "1"))
    except ValueError:
        return 1
    return max(1, min(16, n))


def _inproc_pass_budget_s() -> float:
    """Wall-clock refill budget (seconds) for one pass —
    ``PRECIS_INPROC_PASS_BUDGET_S``, default 120.

    The rolling pool keeps claiming into free slots until the queue is
    empty, the process drain flag is set (:func:`precis.liveness.
    drain_requested` — SIGTERM/SIGINT), or this deadline passes; then it
    stops claiming and joins the in-flight jobs. ``<= 0`` bounds the
    pass to its FIRST fill (the deadline is the pass's own start) — one
    pool's worth claimed, run, joined; the pre-rolling one-batch shape.
    The default matches the coordinator's pass budget
    (``PRECIS_COORDINATOR_PASS_BUDGET_S``): this pass holds the serial
    worker rotation, so a longer budget starves overdue-rescue and the
    other ref-passes of their turn. No unbounded setting on purpose:
    an unbounded refill loop can hold the rotation hostage for hours
    on a long queue; a huge value approximates it.
    """
    return env_float("PRECIS_INPROC_PASS_BUDGET_S", 120.0)


#: Seconds the in-flight ``wait`` blocks before re-polling the queue:
#: the empty-queue latch is re-armed on every wake — completion or
#: this tick — so a job queued while only a long job ran (or one a
#: per-type running cap / the reserve held back) is claimed on the
#: next wake instead of waiting out the long job (gr551639).
_RECLAIM_POLL_S = 10.0

#: Lease a claimed job is stamped with (Stage 1 of the pass) and that a
#: mid-run ``ctx.renew_lease()`` re-extends. See the comment at the claim
#: site for why 90 minutes.
_LEASE_S = 90 * 60

#: Attempts for a ``ctx.append_chunk`` that hits an ``(ref_id, ord)`` race.
_APPEND_RETRIES = 3

#: ``ctx.meta`` key a lost ``ctx.renew_lease()`` stamps — the claim was
#: reclaimed by another worker generation, so this run is superseded and must
#: not write a terminal status. Same key ``job_inproc`` uses.
_LEASE_LOST_META_KEY = "_lease_lost"


def _run_job_safe(ctx: DispatchContext) -> bool:
    """Run one claimed job; record + swallow any failure. Returns ok.

    Takes the already-built :class:`DispatchContext` — the caller mints one
    per claimed row before Stage 2 (sequential or thread-pooled) rather than
    threading the raw ``(store, ref_id, title, meta)`` cluster through here
    and :func:`_run_one` separately."""
    store, ref_id = ctx.store, ctx.ref_id
    # gr595536: bind this pool thread to the job so the footprint segment
    # re-baselines here (claim ran on the pass thread) and children this
    # dispatch reaps (claude -p via MeasuredPopen) attribute to this job.
    job_footprint.bind(ref_id)
    try:
        _run_one(ctx)
        return True
    except Exception as exc:  # pragma: no cover — defensive
        log.warning("claude_inproc: job %d raised: %s", ref_id, exc, exc_info=True)
        if ctx.meta.get(_LEASE_LOST_META_KEY):
            # Superseded run: the new claimant owns the job and its terminal
            # status; marking it failed here would clobber a live run.
            log.warning(
                "claude_inproc: job %d lost its lease; not recording failure", ref_id
            )
            return False
        try:
            with store.pool.connection() as conn:
                _append_chunk(
                    store,
                    ref_id,
                    _JOB_EVENT_KIND,
                    f"runner: uncaught exception: {exc!r}",
                    conn=conn,
                )
                if jobapi.on_run():
                    run_state.finish(store, ref_id, _FAILED, error=repr(exc), conn=conn)
                else:
                    run_state.finish(store, ref_id, _FAILED, conn=conn)
                conn.commit()
        except Exception:  # pragma: no cover
            log.warning("claude_inproc: failed to record failure", exc_info=True)
        return False
    finally:
        job_footprint.unbind()


def run_claude_inproc_pass(store: Store, *, limit: int = 4) -> dict[str, int]:
    """Process claude_inproc jobs in a rolling pool.

    Returns ``{claimed, ok, failed}`` for runner aggregation.

    ``limit`` is the **per-claim batch size** — each claim transaction
    takes at most ``limit`` rows — NOT a per-pass cap: the pass keeps
    refilling free slots until the queue is empty, the process drain
    flag is set, a rescue pass is due, or the pass wall budget
    (``PRECIS_INPROC_PASS_BUDGET_S``, :func:`_inproc_pass_budget_s`) is
    spent. The caller's ``min(batch_size, 4)`` keeps each claim tx
    small because every claim stamps leases and a job runs a
    multi-minute LLM subprocess; the pool width — not ``limit`` —
    bounds how many jobs run at once.

    With ``PRECIS_INPROC_CONCURRENCY>1`` the jobs run in a rolling
    thread pool (each tick is a blocking subprocess that releases the
    GIL): a job is claimed only when a pool slot is free to start it,
    and every completion triggers the next claim — one long job can
    no longer idle the free slots while a claimed batch joins, and a
    claimed-but-waiting job no longer sits ``STATUS:running`` with
    its lease ticking before it starts (gr551639).
    """
    pool_size = _inproc_concurrency()
    deadline = time.monotonic() + max(0.0, _inproc_pass_budget_s())
    claimed = 0
    ok = 0
    failed = 0

    def _stop_claiming() -> bool:
        """True once the pass must stop claiming new work when the process
        drain flag is set (SIGTERM/SIGINT → :func:`drain_requested`), a
        rescue pass is due, or the wall budget is spent."""
        return drain_requested() or rescue_due() or time.monotonic() >= deadline

    def _claim_slots(want: int) -> list[DispatchContext]:
        """Claim work for ``want`` free pool slots; stamp + ctx per row.

        The FOR UPDATE claim, the ``lease_until`` stamp and the
        ``STATUS:running`` tag must still land in one transaction —
        a claimed row whose lease isn't committed is immediately
        re-claimable by another worker. The claim therefore happens
        at the slot boundary: at most ``want`` rows, one per free
        slot, each submitted the moment the tx commits, so ``running``
        and the 90-min lease begin at actual start (gr551639). The
        bound is real: ``_claim_jobs`` passes
        ``reclaim_counts_toward_limit`` so the starvation-bound
        reclaim pre-pass
        (:func:`~precis.workers.executors._common.claim_executor_jobs`)
        can't push the return over ``want`` — no row is stamped unless
        a slot is free for it now.

        Counters move only after commit: a raised commit rolls every
        stamp back — nothing was claimed or failed — so they must not
        have moved either.
        """
        nonlocal claimed, failed
        ctxs: list[DispatchContext] = []
        n_rows = 0
        n_poisoned = 0
        with store.pool.connection() as conn:
            rows = _claim_jobs(conn, limit=want)
            n_rows = len(rows)
            for ref_id, title, meta in rows:
                # Crash-loop guard (§H piece 3): the bump (epoch or expiry)
                # + the reclaim classification already happened inside
                # claim_executor_jobs; this just applies the cap the way
                # ssh_node's original guard did. Was a known interim gap
                # ("ZERO attempt cap of its own") since claude_inproc's
                # reclaim_stale_running landed — now closed.
                if not jobapi.on_run() and _poison_guard(store, conn, ref_id, meta):
                    n_poisoned += 1
                    continue
                # Lease must outlive the longest possible job. A plan_tick
                # tick can request up to ``timeout_s=3600`` (60 min, per
                # plan_tick.PARAMS_SCHEMA), and the executor does extra work
                # (writing summary / result chunks) after the subprocess
                # returns. A 30-min lease was SHORTER than a long tick, so
                # the lease could expire mid-run and a second worker could
                # re-claim and double-run the job. 90 min covers the max
                # tick + post-processing with margin; the only cost is that
                # a genuinely crashed worker's job stays `running` a bit
                # longer before another worker rescues it (latency, not
                # correctness — crashes are rare).
                if not jobapi.on_run():
                    jobrow_lease.stamp_inproc_lease(conn, job_id=ref_id)
                    _set_status(store, ref_id, _RUNNING, conn=conn)
                ctxs.append(_build_dispatch_context(store, ref_id, title, meta))
            conn.commit()
        claimed += n_rows
        failed += n_poisoned
        return ctxs

    # Stage 2: rolling pool. Top up by claiming only for free slots;
    # every FIRST_COMPLETED wake that frees slots lands here again —
    # until ``_stop_claiming`` says stop. ``queue_empty`` is a skip-hint, not
    # a latch: the wait below also returns on the ``_RECLAIM_POLL_S``
    # tick, and EVERY wake clears it so the fill re-tries — a row
    # queued while a long job ran (or one a per-type cap / the reserve
    # held back) is claimed on the next wake instead of idling behind
    # in-flight work. Then the with-block join drains in-flight work
    # and the pass returns. Unless draining, the first fill always happens:
    # checking the wall budget after that claim lets a zero budget do one
    # fill. Once a stop condition is seen, stop_claiming stays latched
    # through subsequent wakes while the active jobs finish.
    in_flight: set[Future[bool]] = set()
    queue_empty = False
    stop_claiming = drain_requested()
    with ThreadPoolExecutor(max_workers=pool_size) as ex:
        while True:
            while not queue_empty and not stop_claiming and len(in_flight) < pool_size:
                want = pool_size - len(in_flight)
                if limit > 0:
                    want = min(want, limit)
                before = claimed
                for ctx in _claim_slots(want):
                    in_flight.add(ex.submit(_run_job_safe, ctx))
                if claimed == before:
                    queue_empty = True
                stop_claiming = _stop_claiming()
            if not in_flight:
                break
            done, in_flight = wait(
                in_flight, return_when=FIRST_COMPLETED, timeout=_RECLAIM_POLL_S
            )
            for fut in done:
                if fut.result():
                    ok += 1
                else:
                    failed += 1
            queue_empty = False
            stop_claiming = stop_claiming or _stop_claiming()
    return {"claimed": claimed, "ok": ok, "failed": failed}


# ── Per-job dispatch ──────────────────────────────────────────────


def _run_one(ctx: DispatchContext) -> None:
    """Dispatch a single claimed job to its job_type handler.

    Takes the already-built :class:`DispatchContext` (the caller mints it
    once from the claimed row) rather than the raw ``(store, ref_id, title,
    meta)`` cluster — ``ctx.meta`` is the SAME dict object the claim loop's
    ``meta`` local names, so it stays interchangeable with the pre-ctx
    call sites for anything that mutates it in place."""
    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    job_type_name = meta.get("job_type")
    if not job_type_name:
        _record_failure(
            store,
            ref_id,
            "missing meta.job_type",
            gripe_rollback=None,
        )
        return
    spec = get_job_type(str(job_type_name))
    if spec is None:
        _record_failure(
            store,
            ref_id,
            f"unknown job_type {job_type_name!r}; known: {known_job_types()}",
            gripe_rollback=None,
        )
        return

    # Cooperative cancel check before doing real work.
    with store.pool.connection() as conn:
        if _is_cancel_requested(conn, ref_id):
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                "runner: cancel requested before run",
                conn=conn,
            )
            run_state.finish(store, ref_id, _CANCELLED, conn=conn)
            conn.commit()
            return

    # Honor the job's per-todo permission envelope (slice 8) for the whole
    # dispatch: any ``call_claude_agent`` reached inside picks the box up via
    # the executor-scoped active envelope, so its tier-1 deny list applies
    # "regardless of host". Absent/permissive envelope → today's behavior.
    # (fix_gripe, §H cycle a, is the one exception: its shape — full FS
    # access, no DB at all — doesn't fit the write axis's "no-write ⇒ no FS
    # writes either" coupling, so it builds and passes its OWN explicit
    # envelope to ``call_claude_agent`` rather than picking up this
    # job-scoped one; see ``fix_gripe._spawn_claude``.)
    # ``meta.params.envelope`` names a *registered* box (td573740):
    # declared means required — an unknown/empty name fails the job
    # closed here rather than dispatching it unboxed.
    from precis.workers.envelope import (
        UnknownEnvelopeError,
        envelope_for_job,
        envelope_scope,
    )

    try:
        job_envelope = envelope_for_job(meta)
    except UnknownEnvelopeError as exc:
        _record_failure(store, ref_id, str(exc), gripe_rollback=None)
        return
    with envelope_scope(job_envelope):
        # Plugin job_types declare their own ``dispatch`` callable.
        # Built-ins (fix_gripe, plan_tick) leave ``spec.dispatch`` as
        # ``None`` and fall through to the in-tree switch below.
        if spec.dispatch is not None:
            spec.dispatch(ctx, spec)
            if meta.get(_LEASE_LOST_META_KEY):
                # Reclaimed mid-run: the new claimant drives the terminal
                # transition; finalizing here would race it.
                log.warning(
                    "claude_inproc: job %d lost its lease mid-dispatch; "
                    "leaving the terminal transition to the new owner",
                    ref_id,
                )
                return
            # Plugin dispatchers signal *failure* explicitly
            # (``ctx.record_failure`` → ``STATUS:failed``) and *cancellation*
            # via ``ctx.set_status``, but they leave the happy-path transition
            # to the executor: they do their work, append a summary, and return
            # still ``RUNNING``. Mark the job SUCCEEDED here unless the
            # dispatcher already drove it terminal. Without this the job lingers
            # ``running`` until the 1h stuck-job sweeper reaps it as
            # ``claim-orphaned`` → ``failed`` — which, for a recurring
            # ``news_poll`` / ``briefing``, bubbles onto the spawned child and
            # wedges the schedule spawner ("previous still open").
            _finalize_plugin_dispatch(store, ref_id, ctx=ctx)
            return

        if spec.name == "fix_gripe":
            _run_fix_gripe(store, ref_id, spec)
        elif spec.name == "plan_tick":
            _run_plan_tick(store, ref_id, spec)
        elif spec.name == "doctor_tick":
            _run_doctor_tick(store, ref_id, spec)
        else:  # pragma: no cover
            _record_failure(
                store,
                ref_id,
                f"no dispatcher for job_type {spec.name!r}",
                gripe_rollback=None,
            )


def _build_dispatch_context(
    # tests call this directly with a narrow _FakeStore
    store: Any,
    ref_id: int,
    title: str,
    meta: dict[str, Any],
    *,
    pass_deadline: float | None = None,
) -> DispatchContext:
    """Construct a DispatchContext closing over executor helpers.

    Each closure opens its own short-lived DB connection so the
    plugin dispatcher doesn't have to thread a transaction handle
    through its logic. The cost is one connection round-trip per
    call, which matches what the in-tree built-in dispatchers
    (``_run_fix_gripe`` / ``_run_plan_tick``) already pay.
    """
    from precis.workers.executors._context import DispatchContext

    pending_results: list[dict[str, Any]] = []

    def _ctx_set_status(value: str) -> None:
        with store.pool.connection() as conn:
            if value in _TERMINAL:
                if jobapi.on_run() and value == _SUCCEEDED:
                    run_state.finish(
                        store, ref_id, value, results=pending_results, conn=conn
                    )
                else:
                    run_state.finish(store, ref_id, value, conn=conn)
            else:
                _set_status(store, ref_id, value, conn=conn)
            conn.commit()

    def _ctx_append_chunk(kind: str, text: str) -> None:
        # A superseded sibling run of the same job can take the next ord
        # between our MAX(ord) read and the INSERT (gr369528); re-read on a
        # fresh connection instead of failing the caller's per-item handler.
        for attempt in range(_APPEND_RETRIES):
            try:
                with store.pool.connection() as conn:
                    _append_chunk(store, ref_id, kind, text, conn=conn)
                    conn.commit()
                return
            except UniqueViolation:
                if attempt == _APPEND_RETRIES - 1:
                    raise
                log.warning(
                    "claude_inproc: job %d chunk ord collision; retrying", ref_id
                )

    def _ctx_renew_lease() -> bool:
        with store.pool.connection() as conn:
            renewed = _renew_lease_if_mine(conn, ref_id, meta, _LEASE_S)
            conn.commit()
        if not renewed:
            meta[_LEASE_LOST_META_KEY] = True
        return renewed

    def _ctx_result(
        type: str,
        *,
        title: str | None = None,
        text: str | None = None,
        data: Any = None,
        under: int | None = None,
    ) -> None:
        if not jobapi.on_run():
            _ctx_append_chunk("job_result", text or "")
            return
        if under is None:
            with store.tx() as conn:
                run = jobapi.get(conn, ref_id)
            if run is None or run.record is None:
                raise ValueError("Pass under when the run has no thing")
        pending_results.append(
            {"type": type, "title": title, "text": text, "data": data, "under": under}
        )

    @contextmanager
    def _ctx_content() -> Iterator[Content]:
        from precis.content import bind

        with store.tx() as conn:
            yield bind(conn, actor=jobapi.WORKER_ACTOR)

    def _ctx_set_meta(**fields: Any) -> None:
        with store.pool.connection() as conn, conn.transaction():
            if jobapi.on_run():
                if "compute_handle" in fields:
                    if not jobrun.handle_set(
                        conn, ref_id, run_state._holder(), fields.pop("compute_handle")
                    ):
                        raise RuntimeError("compute handle update lost the run holder")
                if "deadline" in fields:
                    if not jobrun.deadline(
                        conn,
                        ref_id,
                        datetime.fromtimestamp(fields.pop("deadline"), UTC),
                        run_state._holder(),
                    ):
                        raise RuntimeError("deadline update lost the run holder")
            released = jobapi.on_run() and "compute_handle_released" in fields
            if released:
                # A released compute handle is the run's handle column.
                if fields.pop("compute_handle_released"):
                    jobrun.handle_close(conn, ref_id)
            if fields or not released:
                _set_meta(conn, ref_id, **fields)

    def _ctx_record_failure(
        reason: str,
        *,
        failure_class: str | None = None,
        open_tag: str | None = None,
        event_detail: str = "",
    ) -> None:
        # ``gripe_rollback=None`` — plugin dispatchers don't have
        # the fix_gripe gripe-link convention. Plugins that DO
        # need a side-effect rollback can do it explicitly via
        # set_status against the linked ref.
        _record_failure(
            store,
            ref_id,
            reason,
            gripe_rollback=None,
            failure_class=failure_class,
            open_tag=open_tag,
            event_detail=event_detail,
        )

    def _ctx_is_cancel_requested() -> bool:
        with store.pool.connection() as conn:
            return _is_cancel_requested(conn, ref_id)

    def _ctx_defer(wake_at: datetime | None, note: str) -> bool:
        # Park the job (STATUS:waiting_time + meta.wake_when at_time) —
        # this lane's Yield; wake_runner re-queues it at the instant.
        with store.pool.connection() as conn:
            parked = _park_job_until(
                store,
                conn,
                ref_id,
                wake_at,
                note,
                submit_attempt=meta.get("submit_attempt"),
                temporary_submit_pin=bool(meta.get("temporary_submit_pin")),
            )
            conn.commit()
        return parked

    return DispatchContext(
        store=store,
        ref_id=ref_id,
        title=title,
        meta=meta,
        set_status=_ctx_set_status,
        append_chunk=_ctx_append_chunk,
        set_meta=_ctx_set_meta,
        record_failure=_ctx_record_failure,
        is_cancel_requested=_ctx_is_cancel_requested,
        renew_lease=_ctx_renew_lease,
        defer=_ctx_defer,
        pass_deadline=pass_deadline,
        result=_ctx_result,
        content=_ctx_content if jobapi.on_run() else None,
        pending_results=pending_results,
    )


def _finalize_plugin_dispatch(
    store: Store, ref_id: int, *, ctx: DispatchContext | None = None
) -> None:
    """Drive a plugin-dispatched job to ``SUCCEEDED`` after a clean run.

    Only transitions a job still in a non-terminal state — a dispatcher
    that already recorded a failure (``STATUS:failed``) or cancellation
    is left untouched; so is one that parked itself (``STATUS:waiting_*``
    via ``ctx.defer``, gr482938 — the wake_runner owns that row's
    re-queue now; flipping it to SUCCEEDED would strand the deferral).
    Idempotent and race-free: ``dispatch`` guarantees one runner per job,
    so the read-then-write needs no extra locking.
    """
    with store.pool.connection() as conn:
        if _current_status(conn, ref_id) not in (*_TERMINAL, *_WAITING):
            if jobapi.on_run() and ctx is not None:
                run_state.finish(
                    store, ref_id, _SUCCEEDED, results=ctx.pending_results, conn=conn
                )
            else:
                run_state.finish(store, ref_id, _SUCCEEDED, conn=conn)
            conn.commit()


def _run_plan_tick(store: Store, ref_id: int, spec: Any) -> None:
    """plan_tick dispatch: invoke the planner LLM under a parent todo.

    The job's ``parent_id`` points at the todo being worked on; the
    planner reads body + ancestry + completed child summaries and
    decides on subtasks / yield / done. Status writes the job row;
    no side effects on a hypothetical "linked gripe" — plan_tick
    parents are todos, not gripes.
    """
    parent_id = _parent_todo_id(store, ref_id)
    if parent_id is None:
        _record_failure(
            store,
            ref_id,
            "plan_tick job has no parent todo",
            gripe_rollback=None,
        )
        return

    from precis.workers.halt_policy import block_reclaimed_recovery

    if block_reclaimed_recovery(store, parent_id, ref_id):
        return

    raw_stream = ""

    def finish_tick(
        store: Store,
        run_id: int,
        state: str,
        *,
        conn: Connection,
        error: str | None = None,
    ) -> bool:
        changed = run_state.finish(store, run_id, state, error=error, conn=conn)
        if jobapi.on_run():
            if not changed:
                raise RuntimeError(
                    "The tick is no longer held; discard its recovery outcome"
                )
            from precis.workers.halt_retry import assess_halt_retry

            run = jobapi.get(conn, run_id)
            assert run is not None
            data = run.data or {}
            safe, reason = assess_halt_retry(raw_stream)
            probe = {
                "run": run_id,
                "created_at": run.created_at.isoformat(),
                "outcome": state,
                "halt": data.get("halt"),
                "resumed_reason": data.get("resumed_reason"),
                "recovery_retry_blocked": data.get("recovery_retry_blocked"),
            }
            Content(conn, actor=jobapi.WORKER_ACTOR).state(
                parent_id, "job.halt_probe", probe
            )
            jobrun.event(
                conn,
                run_id,
                "job.attempt",
                jobapi.WORKER_ACTOR,
                {**probe, "retry_safe": safe, "audit_reason": reason},
                record=parent_id,
            )
        return changed

    # Review-ledger writeback (rung 3b) snapshot — captured BEFORE the
    # LLM runs so a clean completion can tell "reviewer approved" from
    # "reviewer edited the chunk itself" (a future authoring reviewer
    # must not self-approve prose it just wrote). One cheap meta read for
    # every tick; the anchor resolve + sha snapshot only run when this
    # parent IS a review-mode todo.
    review_pass: tuple[str, int, str | None] | None = None
    review_meta = _review_meta(store, parent_id)
    if review_meta is not None:
        persona, anchor = review_meta
        snap = _anchor_chunk_snapshot(store, anchor, persona)
        if snap is not None:
            review_pass = (persona, snap[0], snap[1])

    # ``meta.params`` carries the model (synthesized from the parent's
    # ``meta.llm_tier`` at dispatch time). Pull it from the job ref.
    params = _job_params(store, ref_id)
    from precis.workers.halt_policy import snapshot_halt_tags

    previous_halt_tags = snapshot_halt_tags(store, parent_id)

    t0 = time.perf_counter()
    try:
        outcome = spec.run(
            store=store,
            job_ref_id=ref_id,
            parent_ref_id=parent_id,
            params=params,
        )
    except Exception as exc:
        wall = time.perf_counter() - t0
        with store.pool.connection() as conn:
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: plan_tick raised after {wall:.1f}s: {exc!r}",
                conn=conn,
            )
            finish_tick(store, ref_id, _FAILED, error=repr(exc), conn=conn)
            _set_meta(
                conn,
                ref_id,
                wall_seconds=wall,
            )
            conn.commit()
            from precis.utils.job_bubble import bubble_job_failure

            bubble_job_failure(store, ref_id)
        return

    from precis.utils.claude_agent import stream_final_text
    from precis.utils.tick_conclusion import parse as parse_tick_conclusion

    # ``outcome.stdout`` is now the full stream-json message stream (every
    # turn + tool call/result). The final assistant text is lifted from the
    # trailing result event (falls back to raw stdout on text/stub output),
    # and the WHOLE stream is stored as ``meta.transcript`` for debugging
    # (capped; GC'd by age — see workers/sweeper). The conclusion parser
    # and job_summary continue to see the final text, as before.
    raw_stream = outcome.stdout or ""
    final_text = stream_final_text(raw_stream)
    # A fenced tick's reply is only ever parsed by the scout schema
    # (``plan_tick.run``) — the runner ignores agent-declared control
    # tokens in it (td573740 round 3): a ``verdict: halt`` block is
    # data, not an instruction, and must not tag the parent
    # halt:agent-declared.
    conclusion = None if "envelope" in params else parse_tick_conclusion(final_text)
    # Nor may the raw final message land anywhere a later prompt builds
    # from (td573740 round 4): ``job_summary`` feeds the parent's
    # completed-children digest, so a fenced tick stores the
    # worker-written fixed-format line instead — ``scout: N leads
    # accepted`` / ``scout pass rejected: <token>``, or the fixed
    # fallback when the tick never reached the reply step.
    if "envelope" in params:
        final_text = outcome.worker_summary or "scout: no reply applied"
    # A tick cut off mid-flight by an *exhaustion* — the --max-turns
    # ceiling or the wall-clock timeout — is *resumable*, not failed: a
    # fresh tick continues with a new budget. Don't bubble it as a hard
    # failure (which parks the parent out of the rotation); mark it
    # terminal-but-non-blocking so dispatch re-mints a fresh tick next
    # sweep — bounded by a per-parent streak cap so a tick that *always*
    # runs out can't loop forever burning spend. See CHANGELOG.
    resume_reason = (
        None
        if conclusion is not None and conclusion.verdict == "halt"
        else _resume_reason(outcome, raw_stream)
    )
    recovery_retry_reason = None
    if (
        (resume_reason is not None or outcome.exit_code != 0)
        and not (conclusion is not None and conclusion.verdict == "halt")
        and "envelope" not in params
    ):
        if jobapi.on_run():
            with store.pool.connection() as conn:
                parents = Content(conn, actor=jobapi.WORKER_ACTOR).get(parent_id)
                previous_halt = (
                    parents[0].state.get("factory.halt") if parents else None
                )
        else:
            parent = store.get_ref(kind="todo", id=parent_id)
            previous_halt = (parent.meta or {}).get("halt") if parent else None
        if (
            isinstance(previous_halt, dict)
            and previous_halt.get("retry_released") is True
        ):
            from precis.workers.halt_retry import assess_halt_retry

            safe, reason = assess_halt_retry(raw_stream)
            if not safe:
                recovery_retry_reason = reason

    # gr482938: a *window-scoped* pause (quota taper, dollar cap, a
    # saturated local slot) is a wait-for-window, not a resumable
    # exhaustion — park the SAME job until the router's retry instant
    # instead of ending it succeeded and letting dispatch re-mint a fresh
    # tick that burns the parent's resume streak on consecutive no-op
    # pauses (the streak cap would then bubble a real child-failed for
    # what is a deliberate pause). The wake_runner re-queues this job at
    # the horizon; the parent's re-mint gate sees a live job meanwhile.
    # A pre-flight MCP-gate refusal (``mcp-not-ready``) is the same
    # window — the pass never started, $0, nothing minted — so the job
    # parks at the gate horizon rather than bubbling a hard failure that
    # parks the parent for hours on a 36s blip (gr657599).
    if resume_reason in ("paused", "mcp-not-ready") and recovery_retry_reason is None:
        if resume_reason == "paused":
            note = (
                f"runner: tick paused — {(outcome.stderr or 'window pause')[:400]}; "
                "parked until the window clears or /budget resumes"
            )
        else:
            note = (
                "runner: precis MCP gate refused the tick "
                f"({(outcome.stderr or 'mcp not ready')[:400]}) — the pass "
                "never started; parked to re-run once the server is back"
            )
        with store.pool.connection() as conn:
            parked = _park_job_until(
                store,
                conn,
                ref_id,
                getattr(outcome, "retry_at", None),
                note,
            )
            if parked:
                _set_meta(conn, ref_id, wall_seconds=outcome.duration_s)
                conn.commit()
                return
        # Park cap reached — fall through to the normal resume machinery,
        # which consumes the streak and eventually bubbles.

    with store.pool.connection() as conn:
        _append_chunk(
            store,
            ref_id,
            _JOB_SUMMARY_KIND,
            final_text or "(no output)",
            conn=conn,
        )
        # Full LLM transcript for the Todo-view debugger. Capped at 1 MiB
        # so a runaway tick can't bloat refs.meta; stored on the job ref
        # (not a chunk → never embedded, no migration).
        _TRANSCRIPT_CAP = 1_000_000
        from precis.utils.claude_agent import compact_stream_transcript

        compacted = compact_stream_transcript(raw_stream)
        transcript = compacted[:_TRANSCRIPT_CAP]
        if len(compacted) > _TRANSCRIPT_CAP:
            transcript += "\n…(truncated)"
        if transcript:
            _set_meta(conn, ref_id, transcript=transcript)
        # Structured per-tick audit chunk — slim, grepable summary of
        # what the LLM did. Replaces dumping raw stdout into the
        # parent's re-tick prompt. Builds from the worker_logs query
        # over MCP tool calls correlated by parent_todo. When the LLM
        # included a structured tick-conclusion block at the tail of
        # stdout, its verdict + one-paragraph summary go at the top of
        # this chunk so the parent re-tick reads the synth first.
        # Resolve the resume verdict before rendering the audit chunk so
        # the job_result reads honestly ("resumed (timeout)" vs "failed").
        # The streak read+write happens in this same tx.
        recovery_retry_blocked = recovery_retry_reason is not None
        if recovery_retry_blocked:
            from precis.store.types import Tag

            # Recovery can outlive a manually resolved breaker, or be a
            # repair with no breaker. Neither exhaustion nor pause may
            # reuse its original receipt after an uncertain operation.
            resume_reason = None
            if jobapi.on_run():
                Content(conn, actor=jobapi.WORKER_ACTOR).tag(
                    parent_id, add=["ask-user:uncertain-halt-outcome"]
                )
            else:
                store.add_tag(
                    parent_id,
                    Tag.open("ask-user:uncertain-halt-outcome"),
                    set_by="system",
                    conn=conn,
                )
            _set_meta(conn, ref_id, recovery_retry_blocked=recovery_retry_reason)
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                "runner: recovery interrupted; automatic retry requires review: "
                f"{recovery_retry_reason}",
                conn=conn,
            )
        cap = _resume_streak_cap()
        if resume_reason is not None:
            streak = _bump_resume_streak(conn, parent_id)
            resume = streak <= cap
        else:
            _reset_resume_streak(conn, parent_id)
            streak = 0
            resume = False
        result_text = _build_job_result_text(
            store=store,
            job_ref_id=ref_id,
            parent_ref_id=parent_id,
            model=spec.name,  # actually plan_tick; model is in meta.params.model
            exit_code=outcome.exit_code,
            duration_s=outcome.duration_s,
            conclusion=conclusion,
            resume=(resume_reason, streak, cap) if resume_reason else None,
        )
        _append_chunk(store, ref_id, "job_result", result_text, conn=conn)
        halt_tag = None
        # The runner owns recovery even when the agent's MCP connection is
        # broken. Environmental halts park rather than becoming permanent
        # exclusions; only fully audited ticks are automatically retryable.
        if conclusion is not None and conclusion.verdict == "halt":
            from precis.workers.halt_policy import handle_halt

            halt_tag = handle_halt(
                store,
                conn,
                parent_id,
                ref_id,
                conclusion,
                raw_stream,
                previous_halt_tags=previous_halt_tags,
            )
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: tick declared halt ({conclusion.halt_class or 'infra'}) "
                f"— parent tagged {halt_tag}; recovery context stored in meta.halt.",
                conn=conn,
            )
        if outcome.stderr:
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"stderr ({len(outcome.stderr)} chars):\n{outcome.stderr[:4000]}",
                conn=conn,
            )
        _set_meta(conn, ref_id, wall_seconds=outcome.duration_s)
        if recovery_retry_blocked:
            finish_tick(store, ref_id, _SUCCEEDED, conn=conn)
            conn.commit()
            return
        if halt_tag is not None:
            # A declared halt is handled parent state, including when the
            # subprocess also exited nonzero. Bubbling child-failed or
            # auto-decomposing here would add a second permanent blocker.
            finish_tick(store, ref_id, _SUCCEEDED, conn=conn)
            conn.commit()
            if halt_tag == "halt:misconceived":
                from precis.workers.halt_policy import alert_misconceived_halt

                try:
                    alert_misconceived_halt(store, parent_id, ref_id)
                except Exception:
                    log.exception(
                        "plan_tick: failed to alert terminal misconceived todo #%d",
                        parent_id,
                    )
            return
        if outcome.exit_code == 0 or resume:
            # Clean tick, or a resumable exhaustion (max-turns / timeout)
            # under the cap: mark succeeded (terminal + non-blocking) so
            # dispatch re-mints a fresh tick. child_job_succeeded is
            # guarded for meta.llm_tier-set parents, so this never
            # auto-closes the parent.
            if resume:
                _set_meta(
                    conn,
                    ref_id,
                    resumed_reason=resume_reason,
                    resume_streak=streak,
                )
                _append_chunk(
                    store,
                    ref_id,
                    _JOB_EVENT_KIND,
                    f"runner: tick hit {resume_reason} (resumable, streak "
                    f"{streak}/{cap}); not bubbling — a fresh tick will "
                    f"continue next dispatch sweep.",
                    conn=conn,
                )
            finish_tick(store, ref_id, _SUCCEEDED, conn=conn)
            if not resume:
                from precis.workers.halt_policy import clear_repair_pending

                clear_repair_pending(conn, parent_id)
        else:
            # A real failure, or a resumable exhaustion past the cap. The
            # latter (resume_reason is not None) is a *structured,
            # self-diagnosed* signal — "this leaf is too wide for one
            # tick" — distinct from a hard crash/tool error, so it gets one
            # shot at auto-recovery before parking (gripe 168886 tier 2):
            # mint a single narrowly-scoped decompose tick instead of
            # bubbling. A hard failure (resume_reason is None) always
            # bubbles immediately, same as before; a *repeat*
            # streak-exhaustion after the decompose attempt also bubbles
            # (the guardrail is one attempt per parent, not a loop).
            # An ``_ENV_OUTAGE_REASONS`` reason is an environment outage,
            # not task width: a decompose tick would burn the same broken
            # env (the 2026-08-15 container-DSN outage ran 18 orphaned
            # ticks this way). Skip the decompose attempt and park
            # explicitly below instead.
            if (
                resume_reason is not None
                and resume_reason not in _ENV_OUTAGE_REASONS
                # A fenced tick gets no auto-decompose: splitting a scout
                # pass is worker-side design, not a recovery the boxed
                # agent can use — a fenced streak past the cap bubbles
                # as a real failure (td573740).
                and "envelope" not in params
                and not _decompose_already_attempted(conn, parent_id)
            ):
                child_id = _mint_auto_decompose(
                    store,
                    conn,
                    parent_id,
                    model=str(params.get("model") or "sonnet"),
                    streak=streak,
                    cap=cap,
                    job_params=params,
                )
                _append_chunk(
                    store,
                    ref_id,
                    _JOB_EVENT_KIND,
                    f"runner: tick hit {resume_reason} {streak} consecutive "
                    f"times (cap {cap}) — not bubbling yet; auto-minted a "
                    f"narrowly-scoped decompose tick (job #{child_id}) to "
                    f"split this leaf into smaller subtasks instead. One "
                    f"auto-decompose attempt per parent — a repeat failure "
                    f"escalates to a real park.",
                    conn=conn,
                )
                finish_tick(store, ref_id, _FAILED, conn=conn)
                conn.commit()
                return
            if resume_reason in _ENV_OUTAGE_REASONS:
                # N consecutive env-outage ticks (zero successful precis
                # calls, or a pre-flight gate that never let one start):
                # the planner is stuck on tooling, not on the task. Park the
                # parent durably (dispatch excludes ``halt``/``halt:*``) so
                # it stops re-minting claude-tier spend into a dead env; the
                # operator un-halts after fixing the outage.
                from precis.store.types import Tag

                store.add_tag(
                    parent_id,
                    Tag.open("halt:planner-stuck"),
                    set_by="system",
                    conn=conn,
                )
                _append_chunk(
                    store,
                    ref_id,
                    _JOB_EVENT_KIND,
                    f"runner: {streak} consecutive {resume_reason} ticks "
                    f"(cap {cap}) — an environment/tooling outage, not task "
                    f"width. Parked the parent halt:planner-stuck; remove "
                    f"the tag once the tick env recovers.",
                    conn=conn,
                )
            elif resume_reason is not None:
                _append_chunk(
                    store,
                    ref_id,
                    _JOB_EVENT_KIND,
                    f"runner: tick hit {resume_reason} {streak} consecutive "
                    f"times (cap {cap}) — bubbling as a real failure "
                    f"(auto-decompose already attempted for this parent). "
                    f"The task likely needs splitting into smaller subtasks.",
                    conn=conn,
                )
            # Transient classification — mirror of ``record_failure`` /
            # the fix_gripe arm (gr456240): a tick that hard-fails on
            # retryable wording (rate / budget / transport, including the
            # MCP-gate refusal text) stamps ``meta.retry_after`` so the
            # sweeper's unpark phase re-arms the parked parent on the real
            # backoff instead of the 12h·2ᴺ cool-down. plan_tick
            # hand-rolls its finalization, so it had the identical gap
            # (gr657599).
            backoff_hours = _classify_transient_backoff_hours(outcome.stderr or "")
            if backoff_hours is not None:
                _set_meta(
                    conn,
                    ref_id,
                    failure_class="transient",
                    retry_after=(
                        datetime.now(UTC) + timedelta(hours=backoff_hours)
                    ).isoformat(),
                    error=_error_meta(outcome.stderr or ""),
                )
            finish_tick(store, ref_id, _FAILED, conn=conn)
            conn.commit()
            from precis.utils.job_bubble import bubble_job_failure

            bubble_job_failure(store, ref_id)
            return
        # Rung 3b writeback fires ONLY for a genuinely-finished review pass:
        # a clean, non-resumed tick that concluded ``verdict: done``. A
        # resumed exhaustion (``resume`` — max-turns / timeout under the cap)
        # or a ``continue``/``yield``/``halt`` verdict means the reviewer did
        # NOT finish the section, so recording an "approved" row would falsely
        # mark an unchecked chunk clean — the one thing the memoized ledger
        # must never do (a *missing* row is cheap: the chunk is simply
        # re-reviewed next fanout; a *false* approval hides an unreviewed
        # section behind a green ✓).
        if (
            review_pass is not None
            and not resume
            and conclusion is not None
            and conclusion.verdict == "done"
        ):
            persona, chunk_id, sha_before = review_pass
            _maybe_record_review_pass(
                store,
                conn,
                review_todo_id=parent_id,
                persona=persona,
                chunk_id=chunk_id,
                sha_before=sha_before,
            )
        conn.commit()


def _build_job_result_text(
    *,
    store: Store,
    job_ref_id: int,
    parent_ref_id: int,
    model: str,
    exit_code: int,
    duration_s: float,
    conclusion: Any = None,
    resume: tuple[str, int, int] | None = None,
) -> str:
    """Render the structured ``chunk_kind='job_result'`` audit text.

    Pulls counts from the DB: files written under the parent's
    workspace during this tick (via ref_events / put-time tagging),
    citations + findings + child todos minted with the project tag.
    Cheap query, runs in the worker's connection.
    """
    # Job timing
    with store.pool.connection() as conn:
        meta_cur: Any
        if jobapi.on_run():
            from precis.content import bind

            run = jobapi.get(conn, job_ref_id)
            cur = (run.started_at, run.finished_at) if run is not None else None
            parents = bind(conn, actor=jobapi.WORKER_ACTOR).get(
                parent_ref_id, follow=False
            )
            meta_cur = (
                (parents[0].data,)
                if parents and isinstance(parents[0].data, dict)
                else None
            )
        else:
            cur = jobrow_held.result_job_timestamps(conn, job_id=job_ref_id)
            # Workspace path & project tag from parent
            meta_cur = todocore_read.fields(
                conn,
                "todo",
                parent_ref_id,
                lambda r: (todocore_read.meta(r),),
                lambda: todorow_data.metadata(conn, ref_id=parent_ref_id),
            )
        if cur is None:
            ts_started, ts_finished = "?", "?"
        else:
            ts_started, ts_finished = str(cur[0]), str(cur[1])
        ws_path = ""
        if meta_cur and meta_cur[0]:
            ws_block = meta_cur[0].get("workspace")
            if isinstance(ws_block, dict):
                ws_path = ws_block.get("path") or ""
        project_tag = ""
        if ws_path:
            project_tag = "project:" + ws_path.rstrip("/").split("/")[-1]
        # Counts under the parent during this tick window
        if jobapi.on_run():
            raise NotImplementedError(
                "job result counts of citations, findings and subtasks"
            )
        cit_count = 0
        finding_count = 0
        child_count = 0
        if project_tag:
            cit_row = todorow_activity.citations_created_since(
                conn, tag=project_tag, since=ts_started
            )
            cit_count = int(cit_row[0]) if cit_row else 0
            finding_row = todorow_activity.findings_created_since(
                conn, tag=project_tag, since=ts_started
            )
            finding_count = int(finding_row[0]) if finding_row else 0
        child_row = todorow_activity.todo_children_created_since(
            conn, parent_id=parent_ref_id, since=ts_started
        )
        child_count = int(child_row[0]) if child_row else 0
    # gr333433: a tick that declares `verdict: done` while minting zero
    # child todos/jobs this tick is the exact shape of the prod incident
    # that motivated the no-shell/no-container contract line above (a
    # tick claimed to have "verified the runtime" and "wrote
    # /data/hello.txt", then self-tagged STATUS:done with no children
    # spawned). This is a WARN, not a hard refusal — a planner
    # legitimately closes a leaf that needed no execution (the
    # `check_status_done_artifact` guardrail already covers the
    # worker-source case where the STATUS:done tag itself lacks
    # evidence) — but it's cheap, already-computed signal worth a log
    # line for anyone auditing a suspicious "done".
    if conclusion is not None and conclusion.verdict == "done" and child_count == 0:
        log.warning(
            "plan_tick: parent #%d ticked verdict=done with zero child "
            "todos/jobs minted this tick — verify the STATUS:done claim "
            "against real evidence, not just the LLM's summary",
            parent_ref_id,
        )
    # Build the text — terse, structured. When the LLM emitted a
    # tick-conclusion block, its synth lives at the top so the parent
    # re-tick reads it before the counts.
    lines: list[str] = []
    if conclusion is not None:
        if conclusion.verdict:
            lines.append(f"verdict (LLM): {conclusion.verdict}")
        if conclusion.summary:
            lines.append("summary (LLM):")
            for ln in conclusion.summary.splitlines():
                lines.append(f"  {ln}")
        if conclusion.files:
            lines.append("files (LLM-claimed): " + ", ".join(conclusion.files))
        if lines:
            lines.append("")
    lines.extend(
        [
            f"ts: {ts_started} → {ts_finished}",
            f"job: #{job_ref_id}  parent: #{parent_ref_id}  model: {model}",
            f"duration: {duration_s:.1f}s  exit: {exit_code}",
            "",
            "Produced this tick:",
            f"  - subtasks minted: {child_count}",
            f"  - citations minted: {cit_count}",
            f"  - findings minted: {finding_count}",
        ]
    )
    if exit_code == 0:
        lines.append("verdict (runner): succeeded")
    elif resume is not None:
        reason, streak, cap = resume
        if streak <= cap:
            lines.append(
                f"verdict (runner): resumed (hit {reason}; streak "
                f"{streak}/{cap}) — a fresh tick continues next sweep"
            )
        else:
            lines.append(
                f"verdict (runner): failed (hit {reason} {streak} times, "
                f"cap {cap}) — split this into smaller subtasks"
            )
    else:
        lines.append("verdict (runner): failed")
    return "\n".join(lines)


def _parent_todo_id(store: Store, job_ref_id: int) -> int | None:
    """Return the parent todo id of a job ref, or None when orphaned."""
    with store.pool.connection() as conn:
        if jobapi.on_run():
            from precis.content import bind

            run = jobapi.get(conn, job_ref_id)
            if run is None or run.parent is None:
                return None
            parents = bind(conn, actor=jobapi.WORKER_ACTOR).get(
                run.parent, follow=False
            )
            return (
                run.parent
                if parents
                and parents[0].type == "todo"
                and parents[0].retired_at is None
                else None
            )
        row = jobrow_held.parent_todo(conn, job_id=job_ref_id)
    return int(row[0]) if row else None


# ── Review-ledger writeback (rung 3b — pass-only, "no record = not
# passed" per me689904 §"Review — the
# memoized approval ledger") ───────────────────────────────────────────
#
# A review-mode plan_tick's parent todo carries meta.review=<persona> +
# meta.anchor='dc<id>' (the same shape predicates.has_review/has_anchor
# read). On a clean SUCCEEDED completion — zero filed findings AND the
# anchor chunk's content_sha unchanged since the tick started — record
# store.drafts.record_review(chunk_id, persona, verdict='approved'). Any findings,
# or a sha that moved (the reviewer edited the chunk itself — future
# authoring reviewers must not self-approve prose they just wrote),
# records nothing: the chunk correctly stays "requires review".
#
# The `toc` persona (item 10, document-altitude review) pins its approval to
# the draft's TOC digest instead of the anchor chunk's content_sha — a
# heading add/remove/rename/reorder moves the digest (no self-approval,
# same mechanism as any other persona's sha check), but a paragraph body edit
# leaves the digest untouched (approval still records — deliberate: the
# toc persona judges outline shape, not prose).


def _review_meta(store: Store, parent_id: int) -> tuple[str, str] | None:
    """``(persona, anchor)`` when ``parent_id`` is a review-mode todo (its
    ``refs.meta`` carries both ``review`` and ``anchor``), else ``None``.

    One cheap read, run for *every* plan_tick — this is the entire
    "is this tick reviewer mode?" cost a non-review tick pays."""
    with store.pool.connection() as conn:
        row = todocore_read.fields(
            conn,
            "todo",
            parent_id,
            lambda r: (
                todocore_read.text(r, "review"),
                todocore_read.text(r, "anchor"),
            ),
            lambda: todorow_data.review_and_anchor(conn, ref_id=parent_id),
        )
    if row is None or not row[0] or not row[1]:
        return None
    return (row[0], row[1])


def _anchor_chunk_snapshot(
    store: Store, anchor: str, persona: str
) -> tuple[int, str | None] | None:
    """Resolve a ``dc<id>`` anchor to ``(chunk_id, sha_before)`` via the
    shared handle resolver (``store.drafts.get_draft_chunk`` — same lookup
    ``predicates.py``'s anchor handling relies on), or ``None`` when the
    anchor doesn't resolve to a live chunk.

    For every persona but ``toc``, ``sha_before`` is the anchor chunk's own
    ``content_sha``. For ``toc`` (item 10 — document-altitude review) the
    approval isn't pinned to any one chunk's text: it's pinned to the
    draft's :meth:`~precis.store._draft_ops.DraftOps.toc_digest`, captured
    here at tick start so the writeback can tell a heading
    add/remove/rename/reorder (digest moved — no self-approval) from a
    paragraph body edit (digest unchanged — approval still stands)."""
    chunk = store.drafts.get_draft_chunk(anchor)
    if chunk is None:
        return None
    if persona == "toc":
        return (chunk.chunk_id, store.drafts.toc_digest(chunk.ref_id))
    with store.pool.connection() as conn:
        row = todorow_body.content_sha(conn, chunk_id=chunk.chunk_id)
    return (chunk.chunk_id, row[0] if row is not None else None)


def _maybe_record_review_pass(
    store: Store,
    conn: Connection,
    *,
    review_todo_id: int,
    persona: str,
    chunk_id: int,
    sha_before: str | None,
) -> None:
    """Record a ``chunk_review`` "approved" verdict for a clean review
    tick — the reviewer filed nothing AND the anchor's watermark
    (the chunk's ``content_sha`` for every persona but ``toc``; the draft's
    TOC digest for ``toc``, item 10) is unchanged since the tick started.
    Called from ``_run_plan_tick``'s success path (gated on a non-resumed
    ``verdict: done`` tick), after ``run_state.finish(..., _SUCCEEDED, ...)``
    and before ``conn.commit()``.

    "Filed nothing" spans BOTH representations a reviewer uses: a
    ``kind='finding'`` child of the review-todo (the persona skills'
    ``put(kind='finding')`` shape) AND an anchored change-request
    ``kind='todo'`` on the chunk (``meta.anchor=dc<id>`` — the shape the
    ``precis-draft-reviewer`` persona files, which is NOT a child of the
    review-todo). Either an open finding of either kind → no approval, so
    a reviewer that raised an issue never also stamps the chunk clean.

    CRITICAL: this runs in the hot executor path for every SUCCEEDED
    plan_tick that is in review mode. Any failure here must never fail
    the job or abort the commit — swallow and log."""
    try:
        finding_row = todorow_tree.live_finding_child_count(
            conn, parent_id=review_todo_id
        )
        if finding_row is not None and int(finding_row[0]) > 0:
            return  # findings filed as kind='finding' children — requires review
        # The draft-reviewer persona files each finding as an anchored
        # change-request kind='todo' (meta.anchor=dc<id>), NOT a
        # kind='finding' child — so also skip approval when this chunk carries
        # any OPEN (not done / won't-do) anchored change-request, matched
        # across stored anchor forms.
        # Conservative by design: an open request from any persona or a human
        # blocks the auto-approval, erring toward "requires review". Shared
        # with the incremental fanout's skip-unsettled check —
        # ``quest.review_guard``.
        if review_guard.has_open_change_request(store, conn, chunk_id):
            return  # an open anchored change-request — requires review
        if persona == "toc":
            # The toc persona's watermark is the draft's TOC digest, not this
            # (or any single) chunk's content_sha — resolve the owning ref
            # via the anchored chunk, recompute the digest now, and compare
            # against the one captured at tick start. A heading rename/
            # reorder/add/remove moves the digest (no self-approval); a
            # paragraph body edit does not (approval still records — the
            # deliberate item-10 semantic difference from chunk personas).
            ref_row = todorow_body.ref_id(conn, chunk_id=chunk_id)
            if ref_row is None:
                return
            digest_now = store.drafts.toc_digest(int(ref_row[0]))
            if digest_now != sha_before:
                return  # a heading moved — no self-approval
            conn.execute(
                """INSERT INTO chunk_review (chunk_id, checker, approved_sha, verdict)
                        VALUES (%s, %s, %s, %s)
                   ON CONFLICT (chunk_id, checker) DO UPDATE
                          SET approved_sha = EXCLUDED.approved_sha,
                              verdict = EXCLUDED.verdict,
                              at = now()""",
                (chunk_id, persona, digest_now, "approved"),
            )
            return
        sha_row = todorow_body.content_sha(conn, chunk_id=chunk_id)
        sha_now = sha_row[0] if sha_row is not None else None
        if sha_now != sha_before:
            return  # the reviewer edited the chunk itself — no self-approval
        store.drafts.record_review(chunk_id, persona, verdict="approved")
    except Exception:
        log.exception(
            "review writeback failed (review_todo=%s chunk=%s persona=%s) — "
            "swallowing; job status/commit is unaffected",
            review_todo_id,
            chunk_id,
            persona,
        )


#: plan_tick's wall-clock timeout sentinel exit code (set by
#: ``PlanTickOutcome`` on ``subprocess.TimeoutExpired``).
_TIMEOUT_EXIT_CODE = 124


#: Resume reasons that mean a dead tick *environment*, not task width:
#: ``no-precis-tools`` (the pass ran but zero precis verbs succeeded) and
#: ``mcp-not-ready`` (the ``_claude_subprocess`` readiness gate refused —
#: the pass never started). A decompose tick would burn the same broken
#: env (the 2026-08-15 container-DSN outage ran 18 orphaned ticks that
#: way), so a streak past the cap skips auto-decompose and parks the
#: parent ``halt:planner-stuck`` for an operator instead of looping
#: (gr657599).
_ENV_OUTAGE_REASONS: frozenset[str] = frozenset({"no-precis-tools", "mcp-not-ready"})


def _resume_reason(outcome: Any, raw_stream: str) -> str | None:
    """Classify a non-zero tick outcome as a *resumable exhaustion* — or
    ``None`` for a clean tick / real error.

    Three exhaustions are resumable (the coroutine was cut off mid-flight,
    a fresh tick continues): the ``--max-turns`` ceiling (a trailing
    ``error_max_turns`` result event), the ``--max-budget-usd`` cap (a
    trailing budget result event — plan_tick sets this cap), and
    the wall-clock timeout (the process was killed, so there's no result
    event — detected by the ``PlanTickOutcome`` timeout sentinel exit code).
    Each is bounded by the same per-parent streak cap so a tick that *always*
    runs out escalates (and splits) instead of looping forever.

    A non-claude transport (the in-process OSS ``tools=`` tick, the LLM routing seam
    unit-4b) emits no stream-json for the parse below, so it sets an explicit
    ``outcome.resume_reason`` instead — honored verbatim here. The claude path
    leaves it ``None`` (the field defaults so), so its classification is the
    stream + exit-code logic below, unchanged/byte-identical."""
    from precis.utils.claude_agent import stream_terminal_reason

    explicit = getattr(outcome, "resume_reason", None)
    if explicit is not None:
        return explicit
    if outcome.exit_code == 0:
        return None
    reason = stream_terminal_reason(raw_stream)
    if reason == "max_turns":
        return "max_turns"
    if reason is not None and "budget" in reason:
        return "budget"
    if outcome.exit_code == _TIMEOUT_EXIT_CODE:
        return "timeout"
    return None


def _resume_streak_cap() -> int:
    """How many *consecutive* resumable-exhaustion ticks (max-turns or
    timeout) to auto-resume before bubbling as a real failure. Default
    3 — enough to ride out a tick that was simply mid-stride, low enough
    that a tick which can never fit in one budget gets escalated (and
    split) instead of looping and burning spend. Clamped to [1, 20].
    ``PRECIS_PLAN_TICK_MAX_TURNS_RESUMES`` is honoured as a back-compat
    alias for the cap."""
    raw = os.environ.get("PRECIS_PLAN_TICK_RESUME_CAP") or os.environ.get(
        "PRECIS_PLAN_TICK_MAX_TURNS_RESUMES", "3"
    )
    try:
        n = int(raw)
    except ValueError:
        n = 3
    return max(1, min(20, n))


def _bump_resume_streak(conn: Connection, parent_ref_id: int) -> int:
    """Increment + return the parent's consecutive resume streak
    (``meta.plan_tick_resume_streak``). One job runs per parent at a
    time (dispatch guarantees no live sibling job), so the read-modify-
    write needs no extra locking."""
    row = todorow_data.plan_tick_resume_streak(conn, ref_id=parent_ref_id)
    streak = (int(row[0]) if row and row[0] is not None else 0) + 1
    todorow_data.set_plan_tick_resume_streak(conn, streak=streak, ref_id=parent_ref_id)
    return streak


def _reset_resume_streak(conn: Connection, parent_ref_id: int) -> None:
    """Drop the parent's resume streak — any non-exhaustion tick (clean
    exit or a real error) ends the run."""
    todorow_data.remove_plan_tick_resume_streak(conn, ref_id=parent_ref_id)


#: ``refs.meta`` key on a plan_tick parent marking that one auto-decompose
#: attempt (gripe 168886 tier 2) has already been minted for it. Read
#: before minting a second one — the guardrail is ONE attempt per parent,
#: ever, so a leaf that stalls again after decomposing escalates straight
#: to a real ``child-failed`` park instead of looping on the same "split
#: it up" prompt.
_DECOMPOSE_ATTEMPTED_KEY = "plan_tick_decompose_attempted"


def _decompose_already_attempted(conn: Connection, parent_ref_id: int) -> bool:
    """True once ``parent_ref_id`` has already had an auto-decompose tick
    minted for it (see :data:`_DECOMPOSE_ATTEMPTED_KEY`).

    Unlocked read-then-write, same as :func:`_bump_resume_streak` just above
    it: safe only because dispatch guarantees exactly one live job per
    parent at a time. A future change that lets multiple ``claude_inproc``
    workers claim ticks for the same parent concurrently would need to add
    locking here too.
    """
    row = todocore_read.fields(
        conn,
        "todo",
        parent_ref_id,
        lambda r: (todocore_read.flag(r, _DECOMPOSE_ATTEMPTED_KEY, False),),
        lambda: todorow_data.boolean_meta_value(
            conn, key=_DECOMPOSE_ATTEMPTED_KEY, ref_id=parent_ref_id
        ),
    )
    return bool(row[0]) if row else False


def _mint_auto_decompose(
    store: Store,
    conn: Connection,
    parent_ref_id: int,
    *,
    model: str,
    streak: int,
    cap: int,
    job_params: Mapping[str, Any] | None = None,
) -> int:
    """Mint one narrowly-scoped ``plan_tick`` follow-up tick under
    ``parent_ref_id`` with ``params.decompose=True``, instead of bubbling a
    streak-exhaustion failure (gripe 168886 tier 2).

    Refuses outright on a fenced tick (``'envelope' in job_params`` —
    td573740): the minted child would carry ``params.decompose`` without
    the scout box, and a fenced pass has no business recovering through
    an unboxed tick. The caller's condition skips first, so reaching
    this raise means a new call site forgot the guard.

    Reuses the ``plan_tick`` job_type as-is — no new registry entry, no
    executor wiring — the decompose tick is just a normal plan_tick job the
    ``claude_inproc`` executor claims and runs like any other; the only
    difference is ``plan_tick.run`` prepending a forcing instruction to the
    user prompt (see :data:`~precis.workers.job_types.plan_tick._DECOMPOSE_INSTRUCTION`)
    that tells the planner to read the brief + the prior failed attempts
    (already visible in the normal prompt's "Children status" block — every
    earlier plan_tick job under this parent carries a ``job_result`` chunk)
    and mint 2-5 child subtasks instead of attempting the task itself.

    Stamps :data:`_DECOMPOSE_ATTEMPTED_KEY` on the parent (the guardrail)
    and resets the resume streak so the decompose tick starts clean.
    Shares ``conn`` with the caller's transaction so the mint, the flag,
    and the streak reset commit atomically with the failed job's own
    status flip.
    """
    from precis.workers._mint import mint_background_job

    if job_params is not None and "envelope" in job_params:
        raise ValueError("auto-decompose refused: fenced tick")

    # Propagate the parent's prio onto the minted job, same as the normal
    # dispatch.py mint path (``_claim_and_dispatch``) — otherwise an urgent
    # (low-number) parent's decompose tick lands at the claim-order default
    # (COALESCE(prio, 5), _common.py::claim_executor_jobs, ASC = lower-first)
    # and queues behind every more-urgent prio<5 job, defeating the point of
    # an urgent auto-recovery.
    if todocore_read.on_core("todo"):
        found = todocore_read.records(todocore_read.reader(conn), [parent_ref_id]).get(
            parent_ref_id
        )
        parent_prio = None if found is None else todocore_read.priority(found)
    else:
        parent_prio_row = todorow_identity.priority(conn, ref_id=parent_ref_id)
        parent_prio = (
            int(parent_prio_row[0])
            if parent_prio_row and parent_prio_row[0] is not None
            else None
        )

    child = mint_background_job(
        store,
        conn=conn,
        job_type="plan_tick",
        executor=_EXECUTOR_NAME,
        title=f"plan_tick decompose (auto-mint under todo:{parent_ref_id})",
        params={"model": model, "decompose": True},
        parent_id=parent_ref_id,
        prio=parent_prio,
        meta_extra={"dispatched_from_todo": parent_ref_id},
    )
    _set_meta(conn, parent_ref_id, **{_DECOMPOSE_ATTEMPTED_KEY: True})
    _reset_resume_streak(conn, parent_ref_id)
    store.append_event(
        parent_ref_id,
        source="claude_inproc",
        event="auto-decompose-minted",
        payload={"job_id": int(child.id), "streak": streak, "cap": cap},
        conn=conn,
    )
    log.info(
        "claude_inproc: parent #%d hit resume-streak exhaustion %d/%d — "
        "auto-minted decompose job #%d instead of bubbling",
        parent_ref_id,
        streak,
        cap,
        child.id,
    )
    return int(child.id)


def _job_params(store: Store, job_ref_id: int) -> dict[str, Any]:
    """Pull ``meta.params`` from a job ref as a plain dict."""
    with store.pool.connection() as conn:
        if jobapi.on_run():
            run = jobapi.get(conn, job_ref_id)
            return dict(run.params or {}) if run is not None else {}
        row = jobrow_held.job_params(conn, job_id=job_ref_id)
    if row is None or row[0] is None:
        return {}
    return dict(row[0])


def _coerce_gripe_id(raw: Any) -> int | None:
    """``params.gripe_id`` may be an int, a numeric string, or garbage —
    coerce leniently, never raise (a malformed param must degrade to "no
    id found", not crash the dispatch)."""
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _reopen_gripe_unless_terminal(
    store: Store, gripe_id: int, conn: Connection
) -> None:
    """Roll a gripe back to ``STATUS:open`` after a failed/skipped fix
    attempt — UNLESS it's terminal (``done``/``wontfix``) or ``verify``.

    gr451170: a fix attempt that fails (or is skipped) after the gripe
    was independently resolved — by a human, or by an earlier attempt —
    while this one was still running must not resurrect it. ``verify``
    gets the same protection (pipeline v2): a deployed fix awaiting its
    probe is left only by the probe's verdict, so a stale job's failure
    must not bounce it back to ``open``. Read the CURRENT status (not a
    snapshot from job start) so this always sees whatever landed most
    recently.
    """
    from precis.workers.job_types.fix_gripe import _NO_DOWNGRADE_GRIPE_STATUSES

    if _current_status(conn, gripe_id) in _NO_DOWNGRADE_GRIPE_STATUSES:
        return
    _set_status(store, gripe_id, "open", conn=conn)


def _run_fix_gripe(store: Store, ref_id: int, spec: Any) -> None:
    """fix_gripe dispatch: find the linked gripe, invoke, transition."""
    params = _job_params(store, ref_id)
    gripe_id = _linked_gripe_id(store, ref_id)
    if gripe_id is None:
        # gr451352: the link is the normal way this dispatch finds its
        # gripe, but a job minted without one (e.g. a pre-link-backfill
        # code path) still carries the id in meta.params — the same
        # fallback dispatch.py's own mint path (_carry_fixes_link) uses.
        # Fall back to it, and backfill the missing link with the SAME
        # store call _carry_fixes_link uses, so later queries (including
        # a re-run of THIS function) see it too.
        gripe_id = _coerce_gripe_id(params.get("gripe_id"))
        if gripe_id is not None:
            with store.pool.connection() as conn:
                store.add_link(
                    src_ref_id=ref_id,
                    dst_ref_id=gripe_id,
                    relation="fixes",
                    set_by="system",
                    conn=conn,
                )
                conn.commit()
    if gripe_id is None:
        _record_failure(
            store,
            ref_id,
            "fix_gripe job has no link='gripe:<id>' rel='fixes' and no params.gripe_id",
            gripe_rollback=None,
        )
        return

    t0 = time.perf_counter()
    try:
        outcome = spec.run(
            store=store,
            job_id=ref_id,
            gripe_id=gripe_id,
            params=params,
        )
    except Exception as exc:
        wall = time.perf_counter() - t0
        with store.pool.connection() as conn:
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: job_type raised after {wall:.1f}s: {exc!r}",
                conn=conn,
            )
            run_state.finish(store, ref_id, _FAILED, conn=conn)
            _set_meta(conn, ref_id, wall_seconds=wall)
            # Roll gripe back to open per failure-rollback policy — unless
            # it's already terminal (gr451170).
            _reopen_gripe_unless_terminal(store, gripe_id, conn)
            _append_chunk(
                store,
                gripe_id,
                _GRIPE_COMMENT_KIND,
                f"[worker:job:{ref_id}] fix attempt crashed: {exc!r}",
                conn=conn,
            )
            conn.commit()
        return

    with store.pool.connection() as conn:
        _append_chunk(store, ref_id, _JOB_SUMMARY_KIND, outcome.summary_text, conn=conn)
        _append_chunk(
            store, gripe_id, _GRIPE_COMMENT_KIND, outcome.gripe_comment_text, conn=conn
        )
        _set_meta(
            conn,
            ref_id,
            wall_seconds=outcome.wall_seconds,
            branch=outcome.branch,
            sha=outcome.sha,
        )
        if outcome.status == "succeeded":
            from precis.workers.job_types.fix_gripe import (
                _NO_DOWNGRADE_GRIPE_STATUSES,
            )

            run_state.finish(store, ref_id, _SUCCEEDED, conn=conn)
            # Never move a ``verify`` (or already-terminal) gripe back to
            # in_review: verify exits only via its probe's verdict.
            if _current_status(conn, gripe_id) not in _NO_DOWNGRADE_GRIPE_STATUSES:
                _set_status(store, gripe_id, "in_review", conn=conn)
        elif outcome.status == "already_fixed":
            # gr454480: the agent verified the defect is already gone. The
            # job did its work, so no failure bubble; the gripe goes to
            # in_review for a human to confirm and close. Never reopen it —
            # the groomer re-mints only STATUS:open gripes, so reopening is
            # what made an already-fixed gripe loop. A gripe that went
            # terminal meanwhile is left as it is — and a ``verify`` gripe
            # keeps its pending probe verdict.
            from precis.workers.job_types.fix_gripe import (
                _NO_DOWNGRADE_GRIPE_STATUSES,
            )

            run_state.finish(store, ref_id, _SUCCEEDED, conn=conn)
            if _current_status(conn, gripe_id) not in _NO_DOWNGRADE_GRIPE_STATUSES:
                _set_status(store, gripe_id, "in_review", conn=conn)
        elif outcome.status == "skipped":
            # A model the Claude CLI cannot run, the
            # container-unavailable fail-closed gate, or a gr451170
            # already-terminal gripe — a clean no-op, not a failure: no
            # bubble. A retryable skip leaves the gripe open for a
            # re-attempt (mirrors the cooperative-cancel treatment above,
            # STATUS:cancelled, no failure bubble); an already-terminal
            # gripe is left exactly as it was.
            run_state.finish(store, ref_id, _CANCELLED, conn=conn)
            _reopen_gripe_unless_terminal(store, gripe_id, conn)
        else:
            run_state.finish(store, ref_id, _FAILED, conn=conn)
            # Roll gripe back to open per failure-rollback policy — unless
            # it's already terminal (gr451170).
            _reopen_gripe_unless_terminal(store, gripe_id, conn)
            # Transient/infra classification (gr456240). This outcome-based
            # failure path hand-rolls its finalization instead of routing
            # through ``_common.record_failure``, so it used to bypass the
            # ``classify_transient_backoff_hours`` / ``meta.retry_after``
            # machinery every other executor gets — an API/usage-limit,
            # auth, or network failure (the agent never ran) latched a plain
            # ``child-failed:`` bubble on the 12h·2ᴺ cool-down, counting down
            # to a terminal ``child-failed-final`` at ``sweeper.UNPARK_CAP``
            # for a reason unrelated to the fix. Stamp ``meta.retry_after``
            # here so the sweeper's unpark phase backs off to the
            # precondition-clear instant (a rate limit's reset) WITHOUT
            # burning an unpark attempt while it's still ahead, exactly as
            # ``record_failure`` does. Content-class failures (the agent ran
            # and failed on the merits) don't match and are unaffected.
            backoff_hours = _classify_transient_backoff_hours(outcome.summary_text)
            if backoff_hours is not None:
                _set_meta(
                    conn,
                    ref_id,
                    failure_class="transient",
                    retry_after=(
                        datetime.now(UTC) + timedelta(hours=backoff_hours)
                    ).isoformat(),
                )
            # Slice-5 failure bubble: tag the parent todo if any.
            # Inside the same tx so the status + bubble commit
            # together; orphan jobs (legacy, no parent_id) just no-op.
            from precis.utils.job_bubble import bubble_job_failure

            bubble_job_failure(store, ref_id, conn=conn)
        conn.commit()


def _run_doctor_tick(store: Store, ref_id: int, spec: Any) -> None:
    """doctor_tick dispatch: run the doctor agent, persist the job's own
    audit trail, finalize.

    Same overall shape as ``_run_plan_tick`` (call ``spec.run``, capture
    the transcript, append ``job_summary``/``job_result``, finalize
    succeeded/failed) but much simpler: a doctor_tick job is parentless
    (system-minted by the cadence scan, like ``draft_refresh``) and has no
    resume-streak / decompose machinery — one tick, one pass, terminal
    either way. The tick's own report-artifact write (today's ``draft``
    ref) already happened inside ``spec.run``; this function only ever
    touches the JOB ref.
    """
    t0 = time.perf_counter()
    try:
        outcome = spec.run(
            store=store, job_ref_id=ref_id, params=_job_params(store, ref_id)
        )
    except Exception as exc:
        wall = time.perf_counter() - t0
        with store.pool.connection() as conn:
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: doctor_tick raised after {wall:.1f}s: {exc!r}",
                conn=conn,
            )
            run_state.finish(store, ref_id, _FAILED, error=repr(exc), conn=conn)
            _set_meta(
                conn,
                ref_id,
                wall_seconds=wall,
            )
            from precis.utils.job_bubble import bubble_job_failure

            bubble_job_failure(store, ref_id, conn=conn)
            conn.commit()
        return

    with store.pool.connection() as conn:
        _append_chunk(
            store,
            ref_id,
            _JOB_SUMMARY_KIND,
            outcome.text or "(no output)",
            conn=conn,
        )
        # Full LLM transcript for the Todo-view debugger, same 1 MiB cap
        # and idiom as plan_tick's — stored on the job ref (never a
        # chunk, so never embedded, no migration).
        _TRANSCRIPT_CAP = 1_000_000
        from precis.utils.claude_agent import compact_stream_transcript

        compacted = compact_stream_transcript(outcome.raw_text)
        transcript = compacted[:_TRANSCRIPT_CAP]
        if len(compacted) > _TRANSCRIPT_CAP:
            transcript += "\n…(truncated)"
        if transcript:
            _set_meta(conn, ref_id, transcript=transcript)
        result_text = (
            f"doctor_tick: exit={outcome.exit_code} duration={outcome.duration_s:.1f}s"
        )
        if outcome.cost_usd is not None:
            result_text += f" cost=${outcome.cost_usd:.4f}"
        if outcome.report_ref_id is not None:
            result_text += f" report=ref:{outcome.report_ref_id}"
        if outcome.error:
            result_text += f" error={outcome.error}"
        _append_chunk(store, ref_id, "job_result", result_text, conn=conn)
        _set_meta(conn, ref_id, wall_seconds=outcome.duration_s)
        if outcome.paused:
            # gr482938: a window-scoped pause parks the SAME job until the
            # router's retry instant instead of failing — a cadence-minted
            # tick has no parent to re-arm it, so a failure would lose the
            # report and trip the all-failing watchdog on a deliberate
            # pause. Cap reached → the normal failure branch below.
            if _park_job_until(
                store,
                conn,
                ref_id,
                outcome.retry_at,
                f"runner: doctor tick paused — {(outcome.error or 'window pause')[:400]}; "
                "parked until the window clears or /budget resumes",
            ):
                conn.commit()
                return
        if outcome.exit_code == 0:
            run_state.finish(store, ref_id, _SUCCEEDED, conn=conn)
        else:
            error_text = outcome.error or f"exit={outcome.exit_code}"
            run_state.finish(store, ref_id, _FAILED, error=error_text, conn=conn)
            # Same transient mirror as plan_tick's failure arm (gr657599):
            # a retryable cause stamps ``meta.retry_after`` so any parked
            # parent re-arms on the real backoff, not the 12h·2ᴺ cool-down.
            backoff_hours = _classify_transient_backoff_hours(error_text)
            if backoff_hours is not None:
                _set_meta(
                    conn,
                    ref_id,
                    failure_class="transient",
                    retry_after=(
                        datetime.now(UTC) + timedelta(hours=backoff_hours)
                    ).isoformat(),
                )
            # Parentless (cadence-minted, like draft_refresh) — a no-op
            # for the common case; harmless when a caller ever gives a
            # doctor_tick job a parent todo.
            from precis.utils.job_bubble import bubble_job_failure

            bubble_job_failure(store, ref_id, conn=conn)
        conn.commit()


__all__ = ["EXECUTOR_PROVIDES", "run_claude_inproc_pass"]
