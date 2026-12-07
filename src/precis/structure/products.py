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
    from psycopg import Connection

    from precis.workers.executors._context import DispatchContext

_UNFINISHED = (*jobapi.LIVE, "failed", "cancelled", "timed-out")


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


def latest_proposal(
    conn: Connection[Any], content: Content, structure_id: int
) -> dict[str, Any] | None:
    """Return the newer of the newest proposal and the newest unfinished request.

    A proposal carries its record ID in ``job_id``; a request that has not
    produced one yet (queued, running, failed, cancelled) carries its run
    number and state.
    """
    records = content.find(
        types="structure_proposal", under=structure_id, order="created", limit=1
    )
    assert isinstance(records, list)
    runs = jobapi.runs(
        conn,
        jobapi.Where(
            job_type="structure_propose", parent=structure_id, states=_UNFINISHED
        ),
        order="newest",
        limit=1,
    )
    if runs and (not records or runs[0].created_at > records[0].created_at):
        run = runs[0]
        return {
            "job_id": run.id,
            "status": run.state,
            "proposal": None,
            "created": run.created_at,
        }
    if not records:
        return None
    record = records[0]
    return {
        "job_id": record.id,
        "status": "succeeded",
        "proposal": record.data if isinstance(record.data, dict) else None,
        "created": record.created_at,
    }
