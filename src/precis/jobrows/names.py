"""The jobrun read contract over live refs job rows.

The lateral projection keeps selection, grouping and ordering on the same
field mapping. Locks name the underlying refs row, so they survive until the
caller's transaction ends. Validation and predicate construction belong to
jobrun; only the fixed holder and lease expressions need translating here.

Claims defer work through lease_until, which therefore also supplies due_at.
Executor deadlines are epoch seconds. Event chunks carry text rather than
structured event names: history uses job_event and preserves text as payload.
Reclaims counts the retained forensic entries in meta.reclaims, a capped array.
RSS observations remain on refs, including retired jobs, as in the existing
footprint rollups; every observation is retained, so kept equals n.
A row carrying several STATUS tags reads as its terminal one, else its newest.
Waiting and legacy running timestamps come from that STATUS tag;
terminal rows lacking a finish stamp fall back to their last row update.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from mcp_dispatch_pg import Holder
from psycopg import Connection

from precis.jobrun import (
    _GROUPS,
    _ORDERS,
    _RUN_SELECT,
    By,
    Count,
    Event,
    Footprint,
    Order,
    Run,
    Where,
    _choice,
    _nonnegative,
    _where,
)

# Only top-level storage keys consumed by the projection leave scratch data.
# In particular, size and unrelated scheduling bookkeeping remain in data.
_DATA_KEYS = """ARRAY[
    'retry_of', 'job_type', 'executor', 'params', 'requires', 'origin',
    'idem_key', 'reserved', 'deadline', 'error', 'footprint', 'reclaims',
    'started_at', 'finished_at', 'lane', 'score', 'wake_when', 'wake_deadline',
    'lease_host', 'lease_process', 'lease_boot_id', 'last_claimed_at',
    'lease_until', 'lease_code', 'compute_handle', 'compute_handle_released'
]::text[]"""
_FROM = f"""FROM public.refs AS j LEFT JOIN LATERAL (
    SELECT t.value, rt.created_at
    FROM public.ref_tags AS rt JOIN public.tags AS t USING (tag_id)
    WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
    ORDER BY t.value IN ('succeeded', 'failed', 'cancelled', 'timed-out') DESC,
             rt.created_at DESC, t.value
    LIMIT 1
) AS status ON true CROSS JOIN LATERAL (
    SELECT j.ref_id AS id, j.ref_id AS record, 1 AS attempt,
        (j.meta->>'retry_of')::bigint AS retry_of, j.parent_id AS parent,
        j.meta->>'job_type' AS job_type, j.meta->>'executor' AS executor,
        j.meta->'params'->>'target_node' AS target_host,
        j.meta->'params' AS params, j.meta->'requires' AS requires,
        j.meta->>'origin' AS origin, j.meta->>'lane' AS share_key,
        COALESCE(j.prio, 5) AS prio, NULL::double precision AS score,
        j.meta->>'idem_key' AS idem_key,
        status.value AS state,
        CASE WHEN status.value IN ('queued', 'yielded') THEN status.created_at
             ELSE j.created_at END AS queued_at,
        COALESCE((j.meta->>'lease_until')::timestamptz, j.created_at) AS due_at,
        CASE WHEN j.meta->>'wake_when' IS NULL
                  AND j.meta->>'wake_deadline' IS NULL THEN NULL
             ELSE COALESCE(NULLIF(j.meta->'wake_when', 'null'::jsonb), '{{}}'::jsonb)
                  || CASE WHEN j.meta->>'wake_deadline' IS NULL THEN '{{}}'::jsonb
                          ELSE jsonb_build_object('deadline', j.meta->'wake_deadline')
                     END END AS wake,
        j.meta->>'lease_host' AS holder_host,
        j.meta->>'lease_process' AS holder_process,
        j.meta->>'lease_boot_id' AS holder_boot,
        COALESCE((j.meta->>'last_claimed_at')::timestamptz,
                 CASE WHEN status.value = 'running' THEN status.created_at END)
            AS claimed_at,
        (j.meta->>'lease_until')::timestamptz AS lease_until,
        j.meta->>'lease_code' AS code,
        COALESCE(jsonb_array_length(NULLIF(j.meta->'reclaims', 'null'::jsonb)), 0)
            AS reclaims,
        j.meta->'reserved' AS reserved, j.meta->'compute_handle' AS handle,
        (j.meta->>'compute_handle' IS NOT NULL AND
         j.meta->>'compute_handle_released' IS DISTINCT FROM 'true') AS handle_open,
        to_timestamp((j.meta->>'deadline')::double precision) AS deadline,
        (j.meta->>'started_at')::timestamptz AS started_at,
        NULL::text AS served_host, NULL::timestamptz AS served_until,
        COALESCE((j.meta->>'finished_at')::timestamptz,
                 CASE WHEN status.value IN ('succeeded', 'failed', 'cancelled', 'timed-out')
                      THEN COALESCE(j.updated_at, j.created_at) END) AS finished_at,
        j.meta->>'error' AS error, j.meta->'footprint' AS footprint,
        NULL::text AS summary, j.meta - {_DATA_KEYS} AS data,
        j.meta AS raw_meta, j.created_at AS created_at,
        COALESCE(j.set_by, 'system') AS created_by
) AS r"""
_JOBS = "j.kind = 'job' AND j.retired_at IS NULL"
_DEAD = """(
    (r.lease_until IS NOT NULL AND r.lease_until < now())
    OR (r.holder_boot IS NOT NULL AND r.holder_boot <> COALESCE(
        (SELECT hh.meta #>> ARRAY['boot_ids', r.holder_process]
         FROM public.host_heartbeat AS hh WHERE hh.host = r.holder_host),
        '__no_advertised_boot_id__'))
)"""


def _columns(expression: str) -> str:
    """Translate only fixed jobrun expressions, never caller SQL."""
    return (
        expression.replace("core.lease_dead(r.claimed_by, r.lease_until)", _DEAD)
        .replace("(r.claimed_by).host", "r.holder_host")
        .replace("(r.claimed_by).process", "r.holder_process")
        .replace("(r.claimed_by).boot", "r.holder_boot")
        .replace("r.claimed_by IS NOT NULL", "r.holder_host IS NOT NULL")
    )


def _predicate(where: Where) -> tuple[str, tuple[Any, ...], bool]:
    predicate, values, filtered = _where(where)
    # Legacy data filters address the original scratch-bearing meta document.
    predicate = _columns(predicate).replace("r.data", "r.raw_meta")
    if where.states is not None:
        # The projected state is a subquery per row; this repeats the filter
        # in a form the planner can start from the tag instead of every job.
        predicate += (
            " AND EXISTS (SELECT 1 FROM public.ref_tags AS st"
            " JOIN public.tags AS sv USING (tag_id) WHERE st.ref_id = j.ref_id"
            " AND sv.namespace = 'STATUS' AND sv.value = ANY(%s::text[]))"
        )
        states = [where.states] if isinstance(where.states, str) else list(where.states)
        values = (*values, states)
    return predicate, values, filtered


def _read_runs(
    connection: Connection[Any], clause: str, values: tuple[Any, ...]
) -> list[Run]:
    rows = connection.execute(
        f"SELECT {_columns(_RUN_SELECT)} {_FROM} WHERE {_JOBS} AND {clause}",
        values,
    ).fetchall()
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


def get(connection: Connection[Any], run: int) -> Run | None:
    """Read a run without acquiring a row lock."""
    rows = _read_runs(connection, "r.id = %s", (run,))
    return rows[0] if rows else None


def hold(connection: Connection[Any], run: int) -> Run | None:
    """Read and lock a run until transaction end, waiting for another holder."""
    rows = _read_runs(connection, "r.id = %s FOR UPDATE OF j", (run,))
    return rows[0] if rows else None


def try_hold(connection: Connection[Any], run: int) -> Run | None:
    """Read and lock a run, returning None immediately if unknown or locked."""
    rows = _read_runs(connection, "r.id = %s FOR UPDATE OF j SKIP LOCKED", (run,))
    return rows[0] if rows else None


def runs(
    connection: Connection[Any],
    where: Where,
    *,
    order: Order = "newest",
    limit: int | None = None,
) -> list[Run]:
    """List matching runs; an unfiltered listing requires an explicit limit."""
    _choice("order", order, tuple(_ORDERS))
    _nonnegative("limit", limit)
    predicate, values, filtered = _predicate(where)
    if not filtered and limit is None:
        raise ValueError("Pass a Where filter or an explicit limit to list runs")
    return _read_runs(
        connection,
        f"{predicate} ORDER BY {_ORDERS[order]} LIMIT %s",
        (*values, limit),
    )


def pick(connection: Connection[Any], where: Where, *, limit: int) -> list[Run]:
    """Lock the oldest matching runs, skipping locks until the limit is filled."""
    _nonnegative("limit", limit)
    if limit is None:
        raise ValueError("Pass a nonnegative integer for limit")
    predicate, values, filtered = _predicate(where)
    if not filtered:
        raise ValueError("Pass a Where filter to pick runs")
    return _read_runs(
        connection,
        f"{predicate} ORDER BY r.id LIMIT %s FOR UPDATE OF j SKIP LOCKED",
        (*values, limit),
    )


def count(
    connection: Connection[Any], where: Where, *, by: Sequence[By] = ()
) -> list[Count]:
    """Count matches by ordered keys, or return exactly one total with no keys."""
    for name in by:
        _choice("by", name, tuple(_GROUPS))
    predicate, values, _ = _predicate(where)
    groups = [_columns(_GROUPS[name]) for name in by]
    columns = ", ".join(groups)
    grouping = (
        " GROUP BY "
        + columns
        + " ORDER BY "
        + ", ".join(column + " NULLS FIRST" for column in groups)
        if groups
        else ""
    )
    rows = connection.execute(
        f"SELECT {columns + ', ' if columns else ''}pg_catalog.count(*), "
        "pg_catalog.min(r.queued_at), pg_catalog.max(r.claimed_at), "
        f"pg_catalog.max(r.finished_at) {_FROM} "
        f"WHERE {_JOBS} AND {predicate}{grouping}",
        values,
    ).fetchall()
    return [Count(tuple(row[: len(by)]), *row[len(by) :]) for row in rows]


def history(
    connection: Connection[Any],
    runs: Sequence[int],
    *,
    names: Sequence[str] | None = None,
    newest: int | None = None,
) -> list[Event]:
    """Read live event chunks oldest first, taking newest named events per run."""
    _nonnegative("newest", newest)
    rows = connection.execute(
        "SELECT e.id, e.run, e.run, e.event, e.actor, e.at, e.payload FROM ("
        "SELECT c.chunk_id AS id, c.ref_id AS run, c.chunk_kind AS event, "
        "COALESCE(c.set_by, 'system') AS actor, c.created_at AS at, "
        "jsonb_build_object('text', c.text) AS payload, "
        "pg_catalog.row_number() OVER (PARTITION BY c.ref_id "
        "ORDER BY c.chunk_id DESC) AS age "
        "FROM public.chunks AS c JOIN public.refs AS j ON j.ref_id = c.ref_id "
        f"WHERE {_JOBS} AND c.retired_at IS NULL AND c.ord >= 0 "
        "AND c.chunk_kind = 'job_event' AND c.ref_id = ANY(%s::bigint[]) "
        "AND (%s::text[] IS NULL OR c.chunk_kind = ANY(%s::text[]))) AS e "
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


def footprints(
    connection: Connection[Any], job_type: str | None = None
) -> list[Footprint]:
    """Aggregate all retained RSS observations by job type and size."""
    rows = connection.execute(
        "SELECT f.job_type, f.size, pg_catalog.count(*), pg_catalog.count(*), "
        "pg_catalog.percentile_cont(0.5) WITHIN GROUP (ORDER BY f.rss), "
        "pg_catalog.percentile_cont(0.95) WITHIN GROUP (ORDER BY f.rss) FROM ("
        "SELECT meta->>'job_type' AS job_type, "
        "CASE WHEN jsonb_typeof(meta->'size'->'name') = 'string' "
        "AND jsonb_typeof(meta->'size'->'value') = 'string' "
        "THEN (meta->'size'->>'name') || '=' || (meta->'size'->>'value') "
        "ELSE '' END AS size, "
        "(meta->'footprint'->>'ru_maxrss_mb')::double precision AS rss "
        "FROM public.refs WHERE kind = 'job' "
        "AND meta->'footprint'->>'ru_maxrss_mb' IS NOT NULL "
        "AND (%s::text IS NULL OR meta->>'job_type' = %s)) AS f "
        "GROUP BY f.job_type, f.size ORDER BY f.job_type, f.size",
        (job_type, job_type),
    ).fetchall()
    return [Footprint(*row) for row in rows]
