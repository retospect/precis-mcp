"""Read durable job results on the caller's connection and transaction.

Results outlive queue runs and the legacy job-row statements. Callers select
the storage path; these readers need neither live runs nor their success tags.
Only kind and anchor_key are declared Content filters; job_type is compared
in the payload after reading every page, before applying a result limit.
"""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor

from precis import jobapi
from precis.content import bind


def _result_payloads(
    conn: Connection | Cursor, *, kind: str, under: int | None = None, **where: Any
) -> list[dict[str, Any]]:
    """Read every matching result without a page-size-dependent evidence cutoff."""
    connection = conn.connection if isinstance(conn, Cursor) else conn
    content = bind(connection, actor=jobapi.WORKER_ACTOR)
    records: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = content.find(
            types="job_result",
            under=under,
            where={"kind": kind, **where},
            order="-created",
            limit=1000,
            offset=offset,
        )
        assert isinstance(page, list)
        records.extend(dict(r.data) for r in page if isinstance(r.data, dict))
        offset += len(page)
        if len(page) < 1000:
            return records


def _result_meta(data: dict[str, Any]) -> dict[str, Any]:
    """Project the payload in the same shape as the legacy job metadata."""
    return {key: value for key, value in data.items() if key not in {"kind", "run"}}


def pourbaix_scan_jobs(
    conn: Connection | Cursor, *, job_type: str, structure_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return structure, run number and scan metadata, newest 100 per structure."""
    rows: list[tuple[Any, ...]] = []
    for sid in sorted(structure_ids):
        records = [
            r
            for r in _result_payloads(conn, kind="structure.pourbaix_scan", under=sid)
            if r.get("job_type") == job_type
        ]
        records.sort(key=lambda r: int(r["run"]), reverse=True)
        rows.extend((sid, r["run"], _result_meta(r)) for r in records[:100])
    return rows


def pathway_seed_partials(
    conn: Connection | Cursor, *, pathway_ref: str
) -> list[tuple[Any, ...]]:
    """Return run number and partial, oldest first, from pathway seed evidence."""
    records = _result_payloads(conn, kind="pathway.seed", under=int(pathway_ref))
    return [
        (r["run"], r["partial"])
        for r in sorted(records, key=lambda r: int(r["run"]))
        if "partial" in r
    ]


def archivable_seed_jobs(
    conn: Connection | Cursor, *, pathway_id: int
) -> list[tuple[Any, ...]]:
    """Return successful seed run numbers and evidence metadata, oldest first."""
    records = _result_payloads(conn, kind="pathway.seed", under=pathway_id)
    return [
        (r["run"], _result_meta(r))
        for r in sorted(records, key=lambda r: int(r["run"]))
    ]


def sibling_coverage_scans(
    conn: Connection | Cursor,
    *,
    job_type: str,
    anchor_key: str,
    structure_id: int | None = None,
) -> list[tuple[Any, ...]]:
    """Return run, model, coverage, engine version and corrections, newest 50."""
    records = [
        r
        for r in _result_payloads(
            conn,
            kind="pathway.coverage_scan",
            under=structure_id,
            anchor_key=anchor_key,
        )
        if r.get("job_type") == job_type
    ]
    return [
        (
            r["run"],
            r.get("model"),
            r.get("coverage"),
            r.get("engine_version"),
            r.get("corrections"),
        )
        for r in sorted(records, key=lambda r: int(r["run"]), reverse=True)[:50]
    ]


def seed_jobs_with_geometry(
    conn: Connection | Cursor, *, pathway_id: int
) -> list[tuple[Any, ...]]:
    """Return successful seed run numbers and metadata with stored geometry."""
    records = _result_payloads(conn, kind="pathway.seed", under=pathway_id)
    return [
        (r["run"], _result_meta(r))
        for r in sorted(records, key=lambda r: int(r["run"]))
        if r.get("structures") not in (None, {})
    ]
