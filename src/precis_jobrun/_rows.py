"""One row layout and holder decoder for selection, locking and writes."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from mcp_dispatch_pg import Holder

from ._predicates import NATIVE, ReadColumns
from ._types import Run


def columns(layout: ReadColumns) -> str:
    """Return all projected columns in the order expected by Run."""
    host, process, boot = layout.holder
    return f"""r.id, r.record, r.attempt, r.retry_of, r.parent, r.job_type,
    r.executor, r.target_host, r.params, r.requires, r.origin, r.share_key,
    r.prio, r.score, r.idem_key, r.state, r.queued_at, r.due_at, r.wake,
    {host}, {process}, {boot},
    r.claimed_at, r.lease_until, r.code, r.reclaims, r.reserved, r.handle,
    r.handle_open, r.deadline, r.started_at, r.finished_at, r.error,
    r.footprint, r.summary, r.data, r.created_at, r.created_by,
    r.served_host, r.served_until"""


_RUN_SELECT = columns(NATIVE)
_APPLY = ", r.apply, r.apply_why, r.applied_at, r.claim_generation"
_RUN_COLUMNS = _RUN_SELECT + _APPLY


def decode(rows: Iterable[tuple[Any, ...]]) -> list[Run]:
    """The composite holder occupies three adjacent SQL columns."""
    return [
        Run(
            *(
                *row[:19],
                None if row[19] is None else Holder(row[19], row[20], row[21]),
                *row[22:],
            )
        )
        for row in rows
    ]
