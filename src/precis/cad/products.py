"""Saved proposals and discussion turns belonging to a CAD part.

Writes queue through the dispatch context so only a successful finish saves
the product. The run's parent owns it: the run's thing can be a job record.
Readers return the page's existing keys, with record IDs in ``job_id``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from precis import jobapi

if TYPE_CHECKING:
    from mcp_dispatch_pg import Content, Record

    from precis.workers.executors._context import DispatchContext


def _write(ctx: DispatchContext, type: str, data: dict[str, Any]) -> None:
    with ctx.store.pool.connection() as conn:
        run = jobapi.get(conn, ctx.ref_id)
    if run is None or run.parent is None:
        raise ValueError("A saved CAD product requires a run parent")
    assert ctx.result is not None
    ctx.result(
        type,
        title=ctx.title,
        text=json.dumps(data),
        data={**data, "run": run.id},
        under=run.parent,
    )


def write_proposal(ctx: DispatchContext, data: dict[str, Any]) -> None:
    """Queue a proposed design for successful completion under its part."""
    _write(ctx, "cad_proposal", data)


def write_turn(ctx: DispatchContext, data: dict[str, Any]) -> None:
    """Queue a discussion answer for successful completion under its part."""
    _write(ctx, "cad_turn", data)


def _proposal(record: Record) -> dict[str, Any]:
    data = record.data if isinstance(record.data, dict) else None
    return {
        "job_id": record.id,
        "status": "succeeded",
        "proposal": data,
        "instruction": (data or {}).get("instruction") or "",
        "created": record.created_at,
    }


def recent_proposals(
    content: Content, cad_id: int, limit: int = 6
) -> list[dict[str, Any]]:
    """Return the part's newest proposals, with their record IDs and times."""
    records = content.find(
        types="cad_proposal", under=cad_id, order="created", limit=limit
    )
    assert isinstance(records, list)
    return [_proposal(record) for record in records]


def proposal_by_id(
    content: Content, cad_id: int, record_id: int
) -> dict[str, Any] | None:
    """Resolve an exact live proposal ID only within the requested part."""
    records = content.get(record_id, follow=False)
    if not records:
        return None
    record = records[0]
    if (
        record.type != "cad_proposal"
        or record.retired_at is not None
        or (record.root != cad_id and record.parent != cad_id)
    ):
        return None
    return _proposal(record)


def discussion_thread(
    content: Content, cad_id: int, limit: int = 40
) -> list[dict[str, Any]]:
    """Return the newest window of discussion in conversational order."""
    records = content.find(types="cad_turn", under=cad_id, order="created", limit=limit)
    assert isinstance(records, list)
    turns = []
    for record in reversed(records):
        data = record.data if isinstance(record.data, dict) else {}
        turns.append(
            {
                "job_id": record.id,
                "status": "succeeded",
                "instruction": data.get("instruction") or "",
                "answer": str(data.get("answer") or ""),
                "created": record.created_at,
            }
        )
    return turns


def prior_turns(
    content: Content,
    cad_id: int,
    exclude_run_id: int,
    limit: int | None = None,
) -> list[dict[str, str]]:
    """Return earlier answers oldest first; the default has no history cap."""
    turns: list[dict[str, str]] = []
    offset = 0
    while limit is None or len(turns) < limit:
        size = 1000 if limit is None else min(1000, limit - len(turns))
        records = content.find(
            types="cad_turn",
            under=cad_id,
            order="-created",
            limit=size,
            offset=offset,
        )
        assert isinstance(records, list)
        for record in records:
            data = record.data if isinstance(record.data, dict) else {}
            if data.get("run") == exclude_run_id:
                continue
            instruction = str(data.get("instruction") or "")
            answer = str(data.get("answer") or "")
            if instruction and answer:
                turns.append({"instruction": instruction, "answer": answer})
        if len(records) < size:
            break
        offset += len(records)
    return turns
