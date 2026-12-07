"""Saved edit proposals belonging to a structure.

The dispatch context saves the queued product only on successful finish.
Placement uses the run's parent because its thing can be a job record.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from precis import jobapi

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content

    from precis.workers.executors._context import DispatchContext


def write_proposal(ctx: DispatchContext, data: dict[str, Any]) -> None:
    """Queue proposed ops for successful completion under the structure."""
    with ctx.store.pool.connection() as conn:
        run = jobapi.get(conn, ctx.ref_id)
    if run is None or run.parent is None:
        raise ValueError("A saved structure product requires a run parent")
    assert ctx.result is not None
    ctx.result(
        "structure_proposal",
        title=ctx.title,
        text=json.dumps(data),
        data={**data, "run": run.id},
        under=run.parent,
    )


def latest_proposal(content: Content, structure_id: int) -> dict[str, Any] | None:
    """Return the newest proposal's data, time and record ID."""
    records = content.find(
        types="structure_proposal", under=structure_id, order="created", limit=1
    )
    assert isinstance(records, list)
    if not records:
        return None
    record = records[0]
    return {
        "job_id": record.id,
        "status": "succeeded",
        "proposal": record.data if isinstance(record.data, dict) else None,
        "created": record.created_at,
    }
