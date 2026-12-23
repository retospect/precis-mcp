"""Scratch data, attributed events, attachments and aggregate queue statistics."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb

from ._predicates import _nonnegative
from ._sql import _json, _scalar
from ._types import Event, Footprint


def data_put(connection: Connection[Any], run: int, patch: dict[str, Any]) -> bool:
    """Merge an object patch, removing top-level keys patched to JSON null."""
    return bool(_scalar(connection, "SELECT job.data_put(%s, %s)", (run, Jsonb(patch))))


def data_cas(
    connection: Connection[Any], run: int, key: str, expected: Any, new: Any
) -> bool:
    """Compare-and-set ONE top-level key of the run's data, in one statement:
    ``key`` becomes ``new`` only while its current value IS NOT DISTINCT
    FROM ``expected`` (``None`` = the key is absent; JSON null is never a
    value here). ``True`` when it was applied. Every other key is left as
    it is. A concurrent writer of the same row blocks on its lock and then
    re-checks the condition against the committed row, so of two writers
    that both expected the same prior value exactly one applies; the other
    gets ``False`` and re-reads. Data that is not an object (or NULL) and a
    missing run apply nothing."""
    if not key or new is None:
        raise ValueError("Pass a key and a non-null new value")
    row = connection.execute(
        "UPDATE job.run AS r SET data = pg_catalog.jsonb_set("
        "COALESCE(r.data, '{}'::jsonb), ARRAY[%s::text], %s::jsonb, true) "
        "WHERE r.id = %s "
        "AND (r.data IS NULL OR pg_catalog.jsonb_typeof(r.data) = 'object') "
        "AND (r.data -> %s::text) IS NOT DISTINCT FROM %s::jsonb "
        "RETURNING 1",
        (key, Jsonb(new), run, key, _json(expected)),
    ).fetchone()
    return row is not None


def attach(
    connection: Connection[Any], run: int, name: str, media: str, bytes: bytes
) -> None:
    """Insert or replace a named attachment in the caller's transaction."""
    connection.execute("SELECT job.attach(%s, %s, %s, %s)", (run, name, media, bytes))


@dataclass(frozen=True, slots=True)
class EventWrite:
    """A named event for a run or its parent record."""

    event: str
    actor: str
    payload: Any = None
    record: int | None = None


def event(connection: Connection[Any], run: int, entry: EventWrite) -> int:
    """Append one attributed event in the caller's transaction."""
    return int(
        _scalar(
            connection,
            "SELECT job.event(%s, %s, %s, %s, %s)",
            (run, entry.event, entry.actor, _json(entry.payload), entry.record),
        )
    )


def rss_p95(
    connection: Connection[Any], job_type: str, size: str = "", min_samples: int = 1
) -> float | None:
    """Read the 95th percentile when enough retained samples exist."""
    value = _scalar(
        connection, "SELECT job.rss_p95(%s, %s, %s)", (job_type, size, min_samples)
    )
    return None if value is None else float(value)


def history(
    connection: Connection[Any],
    runs: Sequence[int],
    *,
    names: Sequence[str] | None = None,
    newest: int | None = None,
) -> list[Event]:
    """Read events oldest first, optionally taking the newest named events per run."""
    _nonnegative("newest", newest)
    rows = connection.execute(
        # Ranking inside each run keeps the plan on the run index: ORDER BY id
        # with LIMIT would let the planner walk the whole table by its key.
        "SELECT e.id, e.run, e.record, e.event, e.actor, e.at, e.payload FROM ("
        "SELECT v.id, v.run, v.record, v.event, v.actor, v.at, v.payload, "
        "pg_catalog.row_number() OVER (PARTITION BY v.run ORDER BY v.id DESC) AS age "
        "FROM core.event AS v WHERE v.run = ANY(%s::bigint[]) "
        "AND (%s::text[] IS NULL OR v.event = ANY(%s::text[]))) AS e "
        "WHERE %s::bigint IS NULL OR e.age <= %s::bigint ORDER BY e.id",
        (
            list(runs),
            None if names is None else list(names),
            None if names is None else list(names),
            newest,
            newest,
        ),
    ).fetchall()
    return [Event(*row) for row in rows]


def lane_seconds(
    connection: Connection[Any], executor: str, host: str, window: timedelta
) -> dict[str, float]:
    """Sum each lane's service on this host within a database-timed window."""
    rows = connection.execute(
        "SELECT lane, seconds FROM job.lane_seconds("
        "%s, %s, pg_catalog.statement_timestamp() - %s::interval)",
        (executor, host, window),
    ).fetchall()
    return {lane: float(seconds) for lane, seconds in rows}


def footprints(
    connection: Connection[Any], job_type: str | None = None
) -> list[Footprint]:
    """Read each type and size's total count and retained sample percentiles."""
    rows = connection.execute(
        "SELECT f.job_type, f.size, f.n, pg_catalog.cardinality(f.samples), p.p50, p.p95 "
        "FROM job.footprint AS f CROSS JOIN LATERAL ("
        "SELECT pg_catalog.percentile_cont(0.5) WITHIN GROUP (ORDER BY s.sample) AS p50, "
        "pg_catalog.percentile_cont(0.95) WITHIN GROUP (ORDER BY s.sample) AS p95 "
        "FROM pg_catalog.unnest(f.samples) AS s(sample)) AS p "
        "WHERE (%s::text IS NULL OR f.job_type = %s) ORDER BY f.job_type, f.size",
        (job_type, job_type),
    ).fetchall()
    return [Footprint(*row) for row in rows]
