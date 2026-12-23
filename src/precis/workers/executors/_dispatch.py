"""Shared context and completion for installed job providers."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from mcp_dispatch_pg import Content
from psycopg import Connection
from psycopg.errors import UniqueViolation

from precis import jobapi, jobrun
from precis.workers import claim_holds, run_state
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
    YIELDED as _YIELDED,
)
from precis.workers.executors._common import (
    append_chunk as _append_chunk,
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
    record_failure as _record_failure,
)
from precis.workers.executors._common import (
    renew_lease_if_mine as _renew_lease_if_mine,
)
from precis.workers.executors._common import (
    set_meta as _set_meta,
)

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.workers.executors._context import DispatchContext
log = logging.getLogger(__name__)
_LEASE_S = 90 * 60
_APPEND_RETRIES = 3
_LEASE_LOST_META_KEY = "_lease_lost"


def _build_dispatch_context(
    # tests call this directly with a narrow _FakeStore
    store: Any,
    ref_id: int,
    title: str,
    meta: dict[str, Any],
    *,
    lease_seconds: int | None = None,
) -> DispatchContext:
    """Construct a DispatchContext closing over executor helpers.

    Each closure opens its own short-lived DB connection so the
    plugin dispatcher doesn't have to thread a transaction handle
    through its logic. The cost is one connection round-trip per
    call, which matches what the in-tree built-in dispatchers
    (``_run_fix_gripe`` / ``_run_plan_tick``) already pay.
    """
    from precis.workers.executors._context import DispatchContext

    grant = claim_holds.captured(meta)
    pending_results: list[dict[str, Any]] = []

    def require_current(conn: Connection) -> None:
        if not claim_holds.current(conn, ref_id, run_state.proof(grant)):
            meta[_LEASE_LOST_META_KEY] = True
            raise RuntimeError("dispatch lost its claim")

    def _ctx_set_status(value: str) -> None:
        with store.pool.connection() as conn:
            if value in _TERMINAL:
                settled = run_state.finish(
                    store,
                    ref_id,
                    value,
                    results=pending_results if value == _SUCCEEDED else (),
                    grant=grant,
                    conn=conn,
                )
                if not settled:
                    meta[_LEASE_LOST_META_KEY] = True
            else:
                require_current(conn)
                raise RuntimeError("set_status requires a terminal outcome on job.run")
            conn.commit()

    def _ctx_append_chunk(kind: str, text: str) -> None:
        # A superseded sibling run of the same job can take the next ord
        # between our MAX(ord) read and the INSERT (gr369528); re-read on a
        # fresh connection instead of failing the caller's per-item handler.
        for attempt in range(_APPEND_RETRIES):
            try:
                with store.pool.connection() as conn:
                    require_current(conn)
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
            ttl = _LEASE_S if lease_seconds is None else lease_seconds
            renewed = _renew_lease_if_mine(conn, ref_id, meta, ttl)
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
            require_current(conn)
            yield bind(conn, actor=jobapi.WORKER_ACTOR)

    def _ctx_set_meta(**fields: Any) -> None:
        with store.pool.connection() as conn, conn.transaction():
            require_current(conn)
            if "compute_handle" in fields:
                if not jobrun.handle_set(
                    conn,
                    ref_id,
                    run_state.proof(grant),
                    fields.pop("compute_handle"),
                ):
                    raise RuntimeError("compute handle update lost the run holder")
            if "deadline" in fields:
                if not jobrun.deadline(
                    conn,
                    ref_id,
                    datetime.fromtimestamp(fields.pop("deadline"), UTC),
                    run_state.proof(grant),
                ):
                    raise RuntimeError("deadline update lost the run holder")
            released = "compute_handle_released" in fields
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
            grant=grant,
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
                grant=grant,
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
        result=_ctx_result,
        content=(_ctx_content),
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
    A dispatcher that gave its row back with a due time left it ``yielded``:
    the queue owns it again, and it is left alone too.
    The final write rechecks the original dispatch grant under the run lock.
    """

    with store.pool.connection() as conn:
        if _current_status(conn, ref_id) not in (*_TERMINAL, *_WAITING, _YIELDED):
            if ctx is not None:
                settled = run_state.finish(
                    store,
                    ref_id,
                    _SUCCEEDED,
                    results=ctx.pending_results,
                    grant=claim_holds.captured(ctx.meta),
                    conn=conn,
                )
                if not settled:
                    ctx.meta[_LEASE_LOST_META_KEY] = True
            else:
                run_state.finish(store, ref_id, _SUCCEEDED, conn=conn)
            conn.commit()
