"""``coordinator`` executor — yield/resume for long-running orchestrators.

A coordinator job (precis-dft's ``dft_campaign`` is the first real
consumer) runs in many short slices over hours, days, or weeks.
Each slice claims the job, runs one phase, and either returns
:class:`Done` (terminal) or :class:`Yield` (pause until a wake
condition fires). The :mod:`precis.workers.wake_runner` watches
for satisfied wake conditions and re-tags paused jobs
``STATUS:queued`` so this executor picks them up again.

This executor is a sibling of :mod:`claude_inproc` — it uses the
same job substrate, the same ``DispatchContext`` shape, and many
of the same helpers (``_set_status`` / ``_append_chunk`` / …).
Differences from ``claude_inproc``:

- ``meta.executor = 'coordinator'`` (not ``'claude_inproc'``).
- Short lease (5 minutes per slice), but renewed periodically WHILE the
  slice runs by a background keepalive thread (:class:`_LeaseKeepalive`,
  gr204309) — a legitimately long-running dispatch (e.g. a ``big``/
  ``frontier`` LLM call under contention) that outlives the raw lease
  window no longer looks lease-expired to an external reaper (the
  quest-loop reconciler's orphan check was cancelling live slices on
  exactly this false signal). Each yield/resume cycle also brings the
  lease back fresh at the next claim; the cumulative lifetime is
  unbounded.
- The claim SQL excludes ``ask-user:*`` / ``halt:*``
  open-namespace exclusion tags via the existing
  :func:`precis.todo.views._doable_exclusion_clause`
  helper. Pause-for-human use the same tagging convention
  Hermes / asa-bot already render in the attention view.
- The dispatcher path is ``spec.dispatch(ctx, spec)`` only —
  built-in fallback ``if/elif`` doesn't apply here (coordinator
  has no built-in job_types).
- A per-pass wall budget (``PRECIS_COORDINATOR_PASS_BUDGET_S``,
  default 120 s; gr549215) bounds how long one pass may hold the
  worker rotation: a >70 min ``survey_extract`` read starved every
  other ref-pass on the agent host's catch-all. The pass stamps its
  deadline on each claimed job's :class:`DispatchContext`
  (``pass_deadline``); a cooperative dispatcher that polls
  :meth:`DispatchContext.budget_exhausted` between units
  (``survey_extract`` between chunks) checkpoints and returns a
  near-immediate ``Yield``. The pass checks the deadline before each
  claim and claims just one job at a time (gr551639), so queued jobs
  never start their leases while waiting for an earlier slice to finish.
  The budget is a slice-boundary bound, not a mid-slice timeout.
- A ``children_done`` ``Yield`` also gets ``meta.wake_deadline`` stamped
  at park time (the child-deadlock wake deadline)
  — MAX of the children's own ``params.resources.wall_seconds`` plus
  margin, floored at ``PRECIS_WAKE_DEADLINE_HOURS`` (default 6h; also the
  fallback when no child declares a budget at all) so a resource-
  serialized fan-out (executor concurrency limit / slot scarcity running
  children one-at-a-time) isn't tripped early by a tight MAX — see
  :func:`_children_wake_deadline_s`. :mod:`precis.workers.wake_runner`
  re-queues a past-deadline parent "woken-degraded" (a ``child-failed:<id>``
  bubble per still
  non-terminal child) instead of waiting on a wake condition an
  unschedulable/stuck child might never satisfy — the master's "a parent
  never blocks forever on a child".

See ``dft-phase-0-pr-3-coordinator-executor`` (git-only) for
the full design rationale.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from psycopg import Connection

from precis import jobapi
from precis.utils import job_footprint
from precis.utils.env import env_float
from precis.workers import claim_holds, run_state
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
    SUCCEEDED as _SUCCEEDED,
)
from precis.workers.executors._common import (
    WAITING_ASK_USER as _WAITING_ASK_USER,
)
from precis.workers.executors._common import (
    WAITING_CHILDREN as _WAITING_CHILDREN,
)
from precis.workers.executors._common import (
    WAITING_MANUAL_KICK as _WAITING_MANUAL_KICK,
)
from precis.workers.executors._common import (
    WAITING_TIME as _WAITING_TIME,
)
from precis.workers.executors._common import (
    append_chunk as _append_chunk,
)
from precis.workers.executors._common import (
    claim_executor_jobs,
)
from precis.workers.executors._common import (
    is_cancel_requested as _is_cancel_requested,
)
from precis.workers.executors._common import (
    record_failure as _record_failure,
)
from precis.workers.executors._common import (
    set_meta as _set_meta,
)

# ``_build_dispatch_context`` stays in ``claude_inproc`` so its helper
# closures bind to that module's globals (which its tests patch); the
# coordinator just reuses it.
from precis.workers.executors._dispatch import _build_dispatch_context
from precis.workers.executors._yield import Done, Yield
from precis.workers.job_types import get_job_type, known_job_types

if TYPE_CHECKING:
    from precis.jobrun import Claim
    from precis.store.store import Store
    from precis.workers.executors._context import DispatchContext
    from precis.workers.executors._yield import WakeWhen

log = logging.getLogger(__name__)


_EXECUTOR_NAME = "coordinator"

#: Map ``WakeWhen.kind`` (defined in ``_yield.py``) onto the
#: closed STATUS:* value the executor sets when persisting a
#: Yield. Centralised so the wake_runner reads the same table.
_STATUS_FOR_WAKE_KIND: dict[str, str] = {
    "children_done": _WAITING_CHILDREN,
    "at_time": _WAITING_TIME,
    "tag_cleared": _WAITING_ASK_USER,
    "tag_added": _WAITING_MANUAL_KICK,
}

# Slice lease. Short on purpose: each active slice is meant to be
# brief (read state, submit children, write checkpoint, yield).
# The cumulative job lifetime is unbounded because each yield
# releases the slot.
_LEASE_MINUTES = 5

#: Keepalive renewal cadence (seconds) — half the lease window, so a
#: single missed/delayed renewal still leaves margin before the lease
#: would otherwise read as expired. Read fresh from the module namespace
#: on every tick (never baked into a default argument) so a test can
#: shrink it via ``monkeypatch.setattr`` instead of sleeping for minutes.
_LEASE_KEEPALIVE_INTERVAL_S = (_LEASE_MINUTES * 60) / 2

#: How long ``_LeaseKeepalive.__exit__`` waits for the background thread
#: to notice ``stop`` and return before giving up — bounds how long a
#: slice's completion can be held up by the keepalive teardown itself.
_LEASE_KEEPALIVE_JOIN_TIMEOUT_S = 5.0

#: Margin (seconds) ADDED on top of the known max child wall-budget before
#: a ``children_done`` wake-deadline fires (§H piece 5, compute-lane-
#: lease-epoch.md) — a child that gets reclaimed/retried under its own
#: executor's attempt cap still needs room beyond one raw ``wall_seconds``
#: before the parent gives up waiting; matches the scale of ``ssh_node``'s
#: own lease margin (``_LEASE_MARGIN_S``).
_WAKE_DEADLINE_MARGIN_S = 3600


def _wake_deadline_hours_default() -> float:
    """Fallback wake-deadline (hours) when NO child in a ``children_done``
    fan-out declares a ``params.resources.wall_seconds`` budget at all.
    ``PRECIS_WAKE_DEADLINE_HOURS``, default 6.0, floor 0.1."""
    raw = os.environ.get("PRECIS_WAKE_DEADLINE_HOURS")
    if raw is None:
        return 6.0
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 6.0


def _children_wake_deadline_s(conn: Connection, child_job_ids: list[int]) -> float:
    """Wall-clock budget (seconds from NOW) before a ``children_done``
    Yield is treated as deadlocked (§H piece 5 — the master's "a parent
    never blocks forever on a child").

    MAX (not sum) of the children's own ``params.resources.wall_seconds``:
    children minted via ``DispatchContext.spawn_child`` fan out and run
    CONCURRENTLY (the coordinator fan-out primitive — see its docstring),
    so the parent's true worst case is bounded by the SLOWEST child, not
    their total; summing would over-count a wide, cheap fan-out and under-
    protect a narrow, expensive one relative to what's actually blocking.

    **Floored at ``PRECIS_WAKE_DEADLINE_HOURS`` (review Finding 5).** A
    naive ``MAX(child wall) + margin`` under-counts a *resource-serialized*
    fan-out: the claiming executor's own concurrency limit (e.g. a GPU
    node running ``limit=1`` ssh_node jobs) or slot scarcity can legitimately
    run a wide fan-out of individually-quick children one at a time — the
    parent's honest wait is the width of the fan-out times each child's
    wall_seconds, not any single child's own budget. Rather than try to
    infer serialization width here, the deadline is floored at the same
    ``PRECIS_WAKE_DEADLINE_HOURS`` default (6h) used when NO child declares
    a budget at all — so a tight MAX can't trip the deadline early on a
    fan-out that's still making honest, one-at-a-time progress. The
    computed MAX+margin still WINS when it exceeds the floor (a genuinely
    long-running child's own budget is respected, never clamped down)."""
    known: list[float] = []
    if child_job_ids:
        for run in jobapi.runs(conn, jobapi.Where(ids=child_job_ids)):
            from precis.jobapi import effective_wall_seconds

            raw = effective_wall_seconds(jobapi.run_meta(run))
            if raw is None:
                continue
            try:
                known.append(float(raw))
            except (TypeError, ValueError):
                continue
    floor_s = _wake_deadline_hours_default() * 3600
    if not known:
        return floor_s
    return max(max(known) + _WAKE_DEADLINE_MARGIN_S, floor_s)


def _pass_budget_s() -> float:
    """Wall budget (seconds) for one :func:`run_coordinator_pass` —
    ``PRECIS_COORDINATOR_PASS_BUDGET_S``, default 120. ``<= 0``
    disables the bound (the pre-gr549215 shape: a pass holds the
    rotation for as long as its longest slice runs).

    The budget is cooperative, not preemptive: each claimed job sees
    the pass deadline on its :class:`DispatchContext`
    (``pass_deadline``), and a dispatcher that polls
    :meth:`~precis.workers.executors._context.DispatchContext.
    budget_exhausted` between units yields with its checkpoint so the
    rotation is released — gr549215: a >70 min ``survey_extract`` held
    ``job_ssh_node``, ``wake_runner``, ``sweeper`` and
    ``quest_loop_reconcile`` off the agent host's catch-all rotation.
    """
    return env_float("PRECIS_COORDINATOR_PASS_BUDGET_S", 120.0)


# ── Claim ─────────────────────────────────────────────────────────


def _claim_jobs(
    conn: Connection, *, limit: int
) -> list[tuple[int, str, dict[str, Any]]]:
    """Lock up to ``limit`` claimable coordinator jobs.

    Same shape as the claude_inproc claim but with ``exclude_paused``:
    rows carrying an open-namespace pause tag (``ask-user:*`` /
    ``halt:*`` / ``child-failed:*``) are skipped via
    the shared exclusion clause so the vocabulary stays in sync with the
    dispatcher's candidate query.

    ``node`` pins a coordinator job to its node the same way ssh_node does: a job
    with ``meta.params.target_node`` set is claimable only by the worker whose
    ``PRECIS_NODE`` matches (jobs without one — the norm — stay claimable by any
    ``system`` worker). This lets a coordinator that needs a node-local resource
    (e.g. ``quest_tick`` reaching the box-local OSS model) run where that
    resource lives.

    ``check_job_type_requires=True`` (gr335087): ``coordinator`` runs on
    every ``system`` worker unconditionally (unlike ``claude_inproc``, which
    is only registered where ``PRECIS_MCP_CONFIG`` marks a claude-capable
    host), yet some coordinator job_types dispatch straight to the claude CLI
    in-line (``quest_tick``'s LLM review/propose slice) rather than only via
    spawned children. Without this, a claude-less host's coordinator worker
    would claim ``quest_tick`` and fail every tick at the LLM stage. See
    ``_coordinator_capability_ok``/``job_type_requires`` in ``_common.py``.
    """
    return claim_executor_jobs(
        conn,
        executor=_EXECUTOR_NAME,
        limit=limit,
        exclude_paused=True,
        node=os.environ.get("PRECIS_NODE"),
        check_job_type_requires=True,
    )


# ── Lease keepalive (gr204309) ─────────────────────────────────────


class _LeaseKeepalive:
    """Background lease-renewal for the duration of ONE claimed slice.

    ``run_coordinator_pass`` stamps ``meta.lease_until`` ONCE, at claim,
    sized to ``_LEASE_MINUTES`` — but the dispatched slice itself
    (``spec.dispatch``) can legitimately run far longer than that (a
    ``big``/``frontier`` LLM call under contention, e.g.). Nothing ever
    renewed the lease mid-slice, so an external reaper reading a stale
    ``lease_until`` as "provably dead" could — and in prod did — cancel a
    job that was still doing real work (gr204309; see
    :func:`precis.quest.loop._reap_orphaned_loop`).

    Used as a context manager wrapping one ``_run_one`` call: a daemon
    thread wakes every :data:`_LEASE_KEEPALIVE_INTERVAL_S` and calls
    :func:`~precis.workers.executors._common.renew_lease_if_mine` on its
    OWN pool connection — never the caller's; the pass's connection is
    not thread-safe to share. ``renew_lease_if_mine`` returning ``False``
    means another worker generation has already reclaimed this job
    (epoch or expiry arm) while this slice kept running: per that
    helper's docstring, the new claimant now owns the job, so the thread
    logs a warning and just stops renewing — it must NOT cancel or
    otherwise touch the still-running slice, only avoid racing the new
    claimant with a stale write. On ``__exit__`` (success or exception)
    the thread is signalled to stop and given
    :data:`_LEASE_KEEPALIVE_JOIN_TIMEOUT_S` to join — a renewal blocked
    in DB I/O when the slice ends can briefly outlive the ``with`` block,
    then self-terminates on its next stop-check (it's a daemon thread and
    at worst performs one extra harmless renewal).
    """

    def __init__(
        self,
        # tests instantiate this directly with a narrow _FakeStore
        store: Any,
        ref_id: int,
        meta: dict[str, Any],
    ) -> None:
        self._store = store
        self._ref_id = ref_id
        # The plugin may mutate its scratch dictionary on another thread.
        self._grant = claim_holds.captured(meta)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _renew_once(self) -> bool:
        with self._store.pool.connection() as conn:
            if self._grant is None:
                return False
            ok = claim_holds.renew(
                conn,
                self._ref_id,
                run_state.proof(self._grant),
                timedelta(minutes=_LEASE_MINUTES),
            )
            conn.commit()
        return ok

    def _run(self) -> None:
        while not self._stop.wait(_LEASE_KEEPALIVE_INTERVAL_S):
            try:
                ok = self._renew_once()
            except Exception:
                log.warning(
                    "coordinator: lease keepalive renewal errored for job "
                    "%d (will retry next tick)",
                    self._ref_id,
                    exc_info=True,
                )
                continue
            if not ok:
                log.warning(
                    "coordinator: lease keepalive lost identity for job %d "
                    "— another worker generation already reclaimed it; "
                    "stopping renewal without touching the running slice",
                    self._ref_id,
                )
                return

    def __enter__(self) -> _LeaseKeepalive:
        self._thread = threading.Thread(
            target=self._run,
            name=f"coordinator-lease-keepalive-{self._ref_id}",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=_LEASE_KEEPALIVE_JOIN_TIMEOUT_S)
            self._thread = None


# ── Pass entry point ──────────────────────────────────────────────


def run_coordinator_pass(
    # tests call this directly with a narrow _FakeStore
    store: Any,
    *,
    limit: int = 4,
) -> dict[str, int]:
    """Process up to ``limit`` coordinator jobs.

    Returns ``{claimed, ok, failed}`` for the ref-pass aggregator.
    Each claimed job runs one slice and either reaches terminal
    status or yields. Wake_runner re-queues yielded jobs when their
    wake condition fires.

    The pass is wall-budgeted (:func:`_pass_budget_s`, gr549215): its
    deadline rides each job's ``ctx.pass_deadline`` so a cooperative
    dispatcher can checkpoint-and-yield between units. Before starting
    another slice, check the deadline and claim only that job. Jobs
    beyond the budget stay queued with no running status or lease.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")

    budget_s = _pass_budget_s()
    deadline = (time.monotonic() + budget_s) if budget_s > 0 else None
    claimed = 0
    ok = 0
    failed = 0
    for _ in range(limit):
        if deadline is not None and time.monotonic() >= deadline:
            log.info(
                "coordinator: pass budget %gs spent after %d slice(s)",
                budget_s,
                claimed,
            )
            break
        with store.pool.connection() as conn:
            rows = _claim_jobs(conn, limit=1)
            if not rows:
                conn.commit()
                break
            ref_id, title, meta = rows[0]
            # Short lease. The slice is meant to finish quickly. NB
            # lease expiry alone does NOT enable takeover: the claim
            # SQL requires STATUS:queued|yielded (see
            # _common.claim_executor_jobs), so a slice that crashes
            # mid-run sits unreachable
            # at STATUS:running until the sweeper terminally fails
            # the whole job at PRECIS_STUCK_JOB_HOURS — despite the
            # valid checkpoint in meta.coordinator_state. Requeue-
            # from-checkpoint (sweeper re-queues a stale coordinator
            # instead of failing it) is future work.
            conn.commit()
        claimed += 1
        grant = claim_holds.captured(meta)
        try:
            begin = run_state.begin(store, ref_id, grant)
            if begin != "run":
                if begin == "cancelled":
                    ok += 1
                else:
                    failed += 1
                continue
            # Built once here — the (store, ref_id, title, meta) cluster
            # this job needs, threaded onward as one DispatchContext rather
            # than four positional args.
            ctx = replace(
                _build_dispatch_context(
                    store, ref_id, title, meta, lease_seconds=_LEASE_MINUTES * 60
                ),
                pass_deadline=deadline,
            )
            # gr204309: keep the claim-time lease alive for the whole
            # slice, not just its first _LEASE_MINUTES — see
            # _LeaseKeepalive's docstring.
            with _LeaseKeepalive(store, ref_id, meta):
                # gr595536: bind this pass thread so the footprint
                # segment baselines on the thread running the job.
                job_footprint.bind(ref_id)
                try:
                    if _run_one(ctx) is False:
                        failed += 1
                        continue
                finally:
                    job_footprint.unbind()
            ok += 1
        except Exception as exc:
            failed += 1
            log.warning("coordinator: job %d raised: %s", ref_id, exc, exc_info=True)
            _record_uncaught(store, ref_id, grant, exc)
    return {"claimed": claimed, "ok": ok, "failed": failed}


def _record_uncaught(
    store: Store, ref_id: int, grant: Claim | None, exc: Exception
) -> None:
    """Record an uncaught slice exception as a failed run.

    The pass logs the traceback before requesting this write.
    A native run whose grant is gone or already
    settled is left untouched. Errors while recording are logged and dropped.
    """
    try:
        with store.pool.connection() as conn:
            if grant is None or not run_state.finish(
                store, ref_id, _FAILED, grant=grant, error=repr(exc), conn=conn
            ):
                return
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: uncaught exception: {exc!r}",
                conn=conn,
            )
            conn.commit()
    except Exception:  # pragma: no cover
        log.warning("coordinator: failed to record failure", exc_info=True)


# ── Per-job dispatch ──────────────────────────────────────────────


def _run_one(ctx: DispatchContext) -> bool:
    """Dispatch a single claimed coordinator job.

    The coordinator path expects every job_type to declare its own
    ``dispatch`` callable — there is no built-in fallback (unlike
    ``claude_inproc`` which still hosts ``fix_gripe`` / ``plan_tick``
    in-tree). A spec without ``dispatch`` is a misconfiguration:
    the submit-time validation in ``JobHandler.put`` rejects
    job_types whose ``COMPATIBLE_EXECUTORS`` doesn't include
    ``coordinator``.

    Takes the already-built :class:`DispatchContext` (the caller mints it
    once from the claimed row, alongside the ``_LeaseKeepalive`` it also
    needs the raw fields for) rather than the raw ``(store, ref_id, title,
    meta)`` cluster.
    """
    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    grant = claim_holds.captured(meta)
    job_type_name = meta.get("job_type")
    if not job_type_name:
        _record_failure(
            store, ref_id, "missing meta.job_type", gripe_rollback=None, grant=grant
        )
        return False
    spec = get_job_type(str(job_type_name))
    if spec is None:
        _record_failure(
            store,
            ref_id,
            f"unknown job_type {job_type_name!r}; known: {known_job_types()}",
            gripe_rollback=None,
            grant=grant,
        )
        return False

    if spec.dispatch is None:
        _record_failure(
            store,
            ref_id,
            (
                f"job_type {spec.name!r} is configured for coordinator but "
                "has no spec.dispatch callable — plugin must export one"
            ),
            gripe_rollback=None,
            grant=grant,
        )
        return False

    # The native boundary handles cancellation under its original grant.

    # The dispatcher returns Done | Yield (see _yield.py). A resumed
    # slice reads its checkpoint from ``ctx.meta['coordinator_state']``
    # (persisted by the previous Yield below). Discarding this return —
    # the bug this method guards against — left the job stuck at
    # STATUS:running, never terminal, never re-queued.
    result = spec.dispatch(ctx, spec)
    return _persist_dispatch_result(store, ref_id, result, ctx=ctx)


def _persist_dispatch_result(
    store: Store,
    ref_id: int,
    result: Any,
    *,
    ctx: DispatchContext | None = None,
) -> bool:
    """Advance a coordinator job from its dispatcher's return.

    ``Done`` → write the ``job_summary`` chunk, merge final scalars into
    ``refs.meta``, transition to ``succeeded`` / ``failed``. ``Yield`` →
    checkpoint ``state`` into ``meta.coordinator_state``, record
    ``meta.wake_when``, and set the ``STATUS:waiting_*`` value the
    wake_runner watches (it re-queues to ``STATUS:queued`` when the wake
    condition fires). Any other return is a contract violation — fail
    loudly rather than leave the job pinned at ``STATUS:running``.
    """
    grant = claim_holds.captured(ctx.meta) if ctx is not None else None
    if grant is None:
        return False
    if isinstance(result, Done):
        return _persist_done(store, ref_id, result, ctx=ctx, grant=grant)
    if isinstance(result, Yield):
        return _persist_yield(store, ref_id, result, grant=grant)
    _record_failure(
        store,
        ref_id,
        f"dispatch returned {type(result).__name__}, expected Done|Yield",
        gripe_rollback=None,
        grant=grant,
    )
    return False


def _persist_done(
    store: Store,
    ref_id: int,
    result: Done,
    *,
    ctx: DispatchContext | None,
    grant: Claim | None,
) -> bool:
    """Write the summary, merge final scalars and settle a ``Done`` job."""
    with store.pool.connection() as conn:
        state = _SUCCEEDED if result.success else _FAILED
        if not run_state.finish(
            store,
            ref_id,
            state,
            grant=grant,
            results=ctx.pending_results if result.success and ctx is not None else (),
            conn=conn,
        ):
            return False
        _append_chunk(store, ref_id, _JOB_SUMMARY_KIND, result.summary, conn=conn)
        if result.summary_meta:
            _set_meta(conn, ref_id, **result.summary_meta)
        conn.commit()
    return True


def _persist_yield(
    store: Store, ref_id: int, result: Yield, *, grant: Claim | None
) -> bool:
    """Checkpoint a ``Yield`` and park the job at its waiting status."""
    wake = result.wake_when
    status = _STATUS_FOR_WAKE_KIND.get(wake.kind)
    if status is None:
        _record_failure(
            store,
            ref_id,
            f"Yield with unknown wake kind {wake.kind!r}; "
            f"known: {sorted(_STATUS_FOR_WAKE_KIND)}",
            gripe_rollback=None,
            grant=grant,
        )
        return False
    wake_document, extra_meta = _yield_wake(store, wake)
    request = run_state.Parking(status, wake_document)
    with store.pool.connection() as conn:
        if not run_state.current(conn, ref_id, grant):
            return False
        # Cancel and checkpoint take the same row lock. If the
        # operator won, settle and keep the last valid checkpoint.
        if _is_cancel_requested(conn, ref_id):
            return run_state.finish(store, ref_id, _CANCELLED, grant=grant, conn=conn)
        if not run_state.park(store, ref_id, request, grant=grant, conn=conn):
            return False
        _set_meta(
            conn,
            ref_id,
            coordinator_state=result.state,
            **extra_meta,
        )
        # A park releases the claim: the lease stamped at claim (and
        # renewed by _LeaseKeepalive during the slice) describes work
        # the worker holds NOW, not this sleep. Left in place it
        # expires while parked and reads as a dead claimant to the
        # quest reconciler's reboot-orphan reap — gr507636: live
        # waiting_time loops were cancelled mid-campaign on exactly
        # that stale lease (wake_runner's _clear_lease only covers
        # the re-queue side of the same window).
        conn.commit()
    return True


def _yield_wake(store: Store, wake: WakeWhen) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a park's wake document and its legacy extra metadata."""
    # A parent waiting on an unschedulable child must eventually wake.
    # Start that deadline when the parent parks.
    extra_meta: dict[str, Any] = {}
    wake_document: dict[str, Any] = {"kind": wake.kind, "payload": wake.payload}
    if wake.kind == "children_done":
        child_ids = [int(c) for c in (wake.payload.get("child_job_ids") or [])]
        with store.pool.connection() as budget_conn:
            deadline_s = _children_wake_deadline_s(budget_conn, child_ids)
        wake_document["deadline"] = time.time() + deadline_s
    return wake_document, extra_meta


__all__ = ["run_coordinator_pass"]
