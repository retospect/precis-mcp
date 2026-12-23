"""Execute a bounded provider callback synchronously and settle its captured grant."""

from __future__ import annotations

import functools
import logging
import os
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from precis import jobapi
from precis.utils import job_footprint
from precis.workers import claim_holds, run_state
from precis.workers.executors import _job_inproc_capabilities as _capabilities
from precis.workers.executors._common import (
    FAILED as _FAILED,
)
from precis.workers.executors._common import (
    JOB_EVENT_KIND as _JOB_EVENT_KIND,
)
from precis.workers.executors._common import (
    RELEASE_LEG_JOB_TYPES,
    claim_executor_jobs,
)
from precis.workers.executors._common import (
    RUNNING as _RUNNING,
)
from precis.workers.executors._common import (
    append_chunk as _append_chunk,
)
from precis.workers.executors._common import (
    current_status as _current_status,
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
from precis.workers.executors._dispatch import (
    _build_dispatch_context,
    _finalize_plugin_dispatch,
)
from precis.workers.job_types import get_job_type, known_job_types

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.workers.executors._context import DispatchContext

log = logging.getLogger(__name__)

_EXECUTOR_NAME = "job_inproc"

#: Lease window (seconds) for a claimed job_inproc job — must comfortably
#: outlive the bounded work order. ``embed_batch``'s default
#: ``params.limit=2000`` chunks at a 32-chunk microbatch is well under this
#: on any real embedder; override via ``PRECIS_JOB_INPROC_LEASE_S`` for a
#: slower host or a larger limit. Clamped to a 60s floor so a misconfigured
#: value can't produce an instantly-expiring lease.
_DEFAULT_LEASE_S = 1800


#: ``ctx.meta`` key a lost renewal stamps (see :func:`renew_own_lease`) —
#: read back by :func:`_run_one` after ``dispatch`` returns to skip the
#: happy-path SUCCEEDED finalize on a job whose lease was reclaimed out
#: from under it mid-drain. Local to this module; not a DB column.
_LEASE_LOST_META_KEY = "_lease_lost"


def _lease_seconds() -> int:
    raw = os.environ.get("PRECIS_JOB_INPROC_LEASE_S")
    if raw is None:
        return _DEFAULT_LEASE_S
    try:
        return max(60, int(raw))
    except ValueError:
        log.warning(
            "job_inproc: PRECIS_JOB_INPROC_LEASE_S=%r is not an int; using default %ds",
            raw,
            _DEFAULT_LEASE_S,
        )
        return _DEFAULT_LEASE_S


class ProcessCapabilities(NamedTuple):
    """Missing local capabilities and types excluded before reading a job."""

    missing: frozenset[str]
    excluded: frozenset[str]


@functools.cache
def process_capabilities() -> ProcessCapabilities:
    """Check fixed process requirements once. Dynamic needs are checked per run."""
    missing = _capabilities.probe_missing()
    if not missing:
        return ProcessCapabilities(frozenset(), frozenset())
    out = _capabilities.excluded_job_types(missing, known_job_types(), get_job_type)
    return ProcessCapabilities(missing, out)


def process_unclaimable_job_types() -> frozenset[str]:
    """Return the SQL exclusions for this process."""
    return process_capabilities().excluded


def conditional_process_ok(needs: frozenset[str]) -> bool:
    """Check the selected program in this process as well as the host."""
    return needs.isdisjoint(process_capabilities().missing)


def renew_own_lease(store: Store, ref_id: int, meta: dict[str, Any]) -> bool:
    """Renew THIS job's own lease mid-drain — called by a long-running
    job_type's dispatch loop (``embed_batch``'s ``claim_batch`` iteration)
    so a batch slower than :func:`_lease_seconds` doesn't get epoch/
    expiry-reclaimed while the original process is still working it (which
    would let a second worker claim the same job — and, for a
    ``requires``-bearing job_type, double-reserve its capacity-limited
    slot — while the first is still running).

    Extends ``lease_until`` by :func:`_lease_seconds` when this claim's
    lease identity still matches the DB row
    (:func:`~precis.workers.executors._common.renew_lease_if_mine`);
    returns that same ``True``/``False``. On ``False`` (lease lost —
    reclaimed by another worker generation), also stamps
    ``meta[_LEASE_LOST_META_KEY] = True`` on the SAME ``meta`` dict object
    the caller holds (mirrors ``DispatchContext.meta`` being the identical
    object ``_run_one`` passed in) so :func:`_run_one` can see it after
    ``dispatch`` returns and skip the happy-path SUCCEEDED finalize — the
    new claimant now owns the job.
    """
    with store.pool.connection() as conn:
        renewed = _renew_lease_if_mine(conn, ref_id, meta, _lease_seconds())
        conn.commit()
    if not renewed:
        meta[_LEASE_LOST_META_KEY] = True
    return renewed


def run_job_inproc_pass(store: Store, *, limit: int = 1) -> dict[str, int]:
    """Claim and execute bounded jobs with the host's available resources."""
    run_state.settle_abandoned_cancels(store, _EXECUTOR_NAME)
    node = os.environ.get("PRECIS_NODE")
    release_only = os.environ.get("PRECIS_JOB_INPROC_RELEASE_ONLY") == "1"
    poisoned = 0
    to_run: list[tuple[int, str, dict[str, Any]]] = []
    with store.pool.connection() as conn:
        rows = claim_executor_jobs(
            conn,
            executor=_EXECUTOR_NAME,
            limit=limit,
            node=node,
            reclaim_stale_running=True,
            respect_reserve=True,
            check_job_type_requires=True,
            exclude_job_types=process_unclaimable_job_types(),
            include_job_types=RELEASE_LEG_JOB_TYPES if release_only else None,
            reclaim_counts_toward_limit=release_only,
        )
        if not rows:
            conn.commit()
            return {"claimed": 0, "ok": 0, "failed": 0}
        for ref_id, title, meta in rows:
            # The bump (epoch or expiry) + reclaim classification already
            # happened inside claim_executor_jobs (§H piece 3); this just
            # applies the cap's consequence, same as every other
            # reclaim_stale_running executor.
            to_run.append((ref_id, title, meta))
        conn.commit()

    ok = 0
    failed = poisoned
    for ref_id, title, meta in to_run:
        # Built once here (not re-derived downstream) — the single
        # (store, ref_id, title, meta) cluster this job needs, threaded
        # onward as one object rather than four positional args.
        ctx = _build_dispatch_context(
            store, ref_id, title, meta, lease_seconds=_lease_seconds()
        )
        try:
            outcome = _run_one(ctx)
            if outcome == "failed":
                failed += 1
            else:
                ok += 1
        except Exception as exc:  # pragma: no cover — defensive
            failed += 1
            log.warning("job_inproc: job %d raised: %s", ref_id, exc, exc_info=True)
            if not _settle_uncaught(store, ref_id, meta, exc):
                continue
        _fire_on_failed(store, ctx, meta)
    return {"claimed": len(rows), "ok": ok, "failed": failed}


def _settle_uncaught(
    store: Store, ref_id: int, meta: dict[str, Any], exc: Exception
) -> bool:
    """Record a dispatch crash as INFRA. Return False to skip ``on_failed``."""
    try:
        # The native finish must be a savepoint. Keep the failure
        # event and classification atomic with the terminal refund.
        with store.tx() as conn:
            if not run_state.finish(
                store,
                ref_id,
                _FAILED,
                error=repr(exc),
                grant=claim_holds.captured(meta),
                conn=conn,
            ):
                return False
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: uncaught exception: {exc!r}",
                conn=conn,
            )
            _set_meta(conn, ref_id, failure_class="infra")
    except Exception:  # pragma: no cover
        log.warning("job_inproc: failed to record failure", exc_info=True)
    return True


def _fire_on_failed(store: Store, ctx: DispatchContext, meta: dict[str, Any]) -> None:
    """Invoke the job_type's ``on_failed`` hook once when the job ended
    ``STATUS:failed`` through its own dispatch (gr503581).

    Skipped when the job's lease was lost mid-dispatch (the row belongs
    to the new claimant — it may not even be failed) and when the row
    isn't actually terminal-failed (a defer parked it ``waiting_*``, or
    it succeeded). The hook's own boundedness is the job_type's call —
    this is only the single, uniform invocation seam.
    """
    if meta.get(_LEASE_LOST_META_KEY):
        return
    spec = get_job_type(str(meta.get("job_type") or ""))
    if spec is None or spec.on_failed is None:
        return
    try:
        with store.pool.connection() as conn:
            grant = claim_holds.captured(meta)
            if grant is not None:
                run = jobapi.get(conn, ctx.ref_id)
                if (
                    run is None
                    or run.state != _FAILED
                    or run.claimed_by != grant.holder
                    or run.claim_generation != grant.generation
                ):
                    return
            elif _current_status(conn, ctx.ref_id) != _FAILED:
                return
        spec.on_failed(ctx)
    except Exception:  # pragma: no cover — the hook must not kill the pass
        log.warning(
            "job_inproc: on_failed hook raised for job %d", ctx.ref_id, exc_info=True
        )


_COUNT_KEYS = ("drained", "embedded", "n")


def _log_done(
    job_type: object, ref_id: int, outcome: str, started: float, result: Any = None
) -> None:
    """One INFO line per finished job so the job_type is greppable in
    ``worker_logs`` (the runner-level pass line only counts claims)."""
    extra = ""
    if isinstance(result, dict):
        for key in _COUNT_KEYS:
            if key in result:
                extra = f" {key}={result[key]}"
                break
    log.info(
        "job_inproc: %s job %d %s in %.1fs%s",
        job_type,
        ref_id,
        outcome,
        time.monotonic() - started,
        extra,
    )


def _run_one(ctx: DispatchContext) -> str:
    """Dispatch one claimed job — plugin ``dispatch`` only. job_inproc has
    no in-tree built-in switch (unlike ``claude_inproc``'s fix_gripe/
    plan_tick) and no legacy blocking-``dispatch``-vs-submit/poll split
    (unlike ``ssh_node``) — every job_type on this lane declares
    ``dispatch``, full stop.

    Takes the already-built :class:`DispatchContext` (the caller mints it
    once from the claimed row) rather than the raw ``(store, ref_id, title,
    meta)`` cluster — ``ctx.meta`` is the SAME dict object the caller's
    ``meta`` local names, so a mid-dispatch mutation (``renew_own_lease``
    stamping :data:`_LEASE_LOST_META_KEY`) is visible here regardless of
    which name reads it back."""
    begin = run_state.begin(ctx.store, ctx.ref_id, claim_holds.captured(ctx.meta))
    if begin != "run":
        ctx.meta[_LEASE_LOST_META_KEY] = begin == "lost"
        return "ok" if begin == "cancelled" else "failed"
    started = time.monotonic()
    # gr595536: bind this pass thread to the job so the footprint segment
    # baselines here and children this dispatch reaps attribute to it.
    job_footprint.bind(ctx.ref_id)
    try:
        outcome, result = _dispatch_one(ctx)
    finally:
        job_footprint.unbind()
    _log_done(ctx.meta.get("job_type"), ctx.ref_id, outcome, started, result)
    return outcome


def _dispatch_one(ctx: DispatchContext) -> tuple[str, Any]:
    """Body of :func:`_run_one`; returns ``(ok|failed, dispatch result)``."""
    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    job_type_name = meta.get("job_type")
    if not job_type_name:
        _record_failure(
            store,
            ref_id,
            "missing meta.job_type",
            gripe_rollback=None,
            failure_class="infra",
            grant=claim_holds.captured(meta),
        )
        return "failed", None
    spec = get_job_type(str(job_type_name))
    if spec is None:
        _record_failure(
            store,
            ref_id,
            f"unknown job_type {job_type_name!r}; known: {known_job_types()}",
            gripe_rollback=None,
            failure_class="infra",
            grant=claim_holds.captured(meta),
        )
        return "failed", None
    if spec.dispatch is None:
        _record_failure(
            store,
            ref_id,
            f"job_type {spec.name!r} has no dispatch(); job_inproc runs "
            "plugin dispatchers only",
            gripe_rollback=None,
            failure_class="infra",
            grant=claim_holds.captured(meta),
        )
        return "failed", None

    from precis.utils.inproc_context import TickContext, tick_context

    # The tick's own source: filed_by.principal and worker_comment_meta
    # read worker:<source> from this ContextVar (principal.current /
    # agentlog.current_source_from_env), so the job's writes stamp
    # worker:<job_type>. Every other TickContext field stays unset —
    # env-reader helpers fall back to os.environ for them.
    with tick_context(TickContext(source=spec.name)):
        result = spec.dispatch(ctx, spec)
    if meta.get(_LEASE_LOST_META_KEY):
        # A mid-drain renewal (renew_own_lease) found this job's lease
        # already reclaimed by another worker generation — the new
        # claimant owns the job now and will drive its own terminal
        # transition. Finalizing here would race it (and, on the
        # happy path, wrongly stamp SUCCEEDED over whatever the new
        # owner is still doing).
        log.warning(
            "job_inproc: job %d's lease was lost mid-dispatch (reclaimed "
            "by another worker generation) — leaving the terminal "
            "transition to the new owner",
            ref_id,
        )
        return "failed", result
    # Mirrors claude_inproc's plugin-dispatch finalize: the dispatcher does
    # its work and appends a summary but leaves the happy-path terminal
    # transition to the executor; a dispatcher that already recorded a
    # failure/cancellation is left untouched.
    _finalize_plugin_dispatch(store, ref_id, ctx=ctx)
    with store.pool.connection() as conn:
        status = _current_status(conn, ref_id)
    if status in {_RUNNING, None}:
        return "failed", result
    return ("failed" if status == _FAILED else "ok"), result


__all__ = ["renew_own_lease", "run_job_inproc_pass"]
