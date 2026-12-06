"""Job-row live outside SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor


def nonterminal_search_count(
    conn: Connection | Cursor, *, terminal_statuses: Sequence[str]
) -> tuple[Any, ...] | None:
    """Return count. Reads meta job_type; also reads ref_tags and tags."""
    return conn.execute(
        """
            SELECT count(*)
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'good_search'
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value = ANY(%s)
                   )
            """,
        (terminal_statuses,),
    ).fetchone()


def idle_lanes(
    conn: Connection | Cursor,
    *,
    terminal_todo_statuses: Sequence[str],
    claimable_statuses: Sequence[str],
    exempt_executors: Sequence[str],
    queued_min_minutes: int,
    window_seconds: float,
    parent_gate_sql: str,
) -> list[tuple[Any, ...]]:
    """Return executor, queued count, oldest queued minutes and paused count. Reads meta executor and started_at plus the supplied parent gate predicate; also reads ref_tags and tags."""
    return conn.execute(
        f"""
        WITH q AS (
          SELECT r.meta->>'executor' AS executor,
                 count(*)::int        AS queued,
                 count(*) FILTER (WHERE {parent_gate_sql})::int
                                      AS paused,
                 min(rt.created_at)   AS oldest
            FROM refs r
            JOIN ref_tags rt ON rt.ref_id = r.ref_id
            JOIN tags t ON t.tag_id = rt.tag_id
           WHERE r.kind = 'job' AND r.retired_at IS NULL
             AND t.namespace = 'STATUS' AND t.value = ANY(%s)
             AND r.meta->>'executor' IS NOT NULL
             AND r.meta->>'executor' <> ALL(%s)
           GROUP BY 1
          HAVING min(rt.created_at) < now() - make_interval(mins => %s)
        )
        SELECT q.executor, q.queued,
               floor(extract(epoch FROM now() - q.oldest) / 60)::int,
               q.paused
          FROM q
         WHERE NOT EXISTS (
                 SELECT 1 FROM refs r
                   JOIN ref_tags rt ON rt.ref_id = r.ref_id
                   JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE r.kind = 'job' AND r.retired_at IS NULL
                    AND t.namespace = 'STATUS' AND t.value = 'running'
                    AND r.meta->>'executor' = q.executor)
           AND NOT EXISTS (
                 SELECT 1 FROM refs r
                  WHERE r.kind = 'job' AND r.retired_at IS NULL
                    AND r.meta->>'executor' = q.executor
                    AND (r.meta->>'started_at')::timestamptz
                          >= now() - make_interval(secs => %s))
         ORDER BY q.executor
        """,
        (
            terminal_todo_statuses,
            claimable_statuses,
            exempt_executors,
            queued_min_minutes,
            window_seconds,
        ),
    ).fetchall()


def datasheet_pull_in_flight(
    conn: Connection | Cursor,
    *,
    job_type: str,
    lcsc: str,
    terminal_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Return one when a datasheet pull is in flight. Reads meta job_type and params.lcsc; also reads ref_tags and tags."""
    return conn.execute(
        "SELECT 1 FROM refs r "
        "WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "  AND r.meta->>'job_type' = %s "
        "  AND r.meta->'params'->>'lcsc' = %s "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
        "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
        "      AND t.value = ANY(%s)) "
        "LIMIT 1",
        (job_type, lcsc, terminal_statuses),
    ).fetchone()


def status_running_jobs(
    conn: Connection | Cursor, *, status_namespace: str, running_status: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, meta and status created_at. Returns whole meta without selecting keys; also reads ref_tags and tags."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, r.meta, rt.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND t.namespace = %s AND t.value = %s
             ORDER BY rt.created_at DESC
            """,
        (status_namespace, running_status),
    ).fetchall()


def status_queued_jobs(
    conn: Connection | Cursor,
    *,
    status_namespace: str,
    claimable_statuses: Sequence[str],
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, meta and created_at. Returns whole meta without selecting keys; also reads ref_tags and tags."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, r.meta, r.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND t.namespace = %s AND t.value = ANY(%s)
             ORDER BY r.created_at ASC
            """,
        (status_namespace, claimable_statuses),
    ).fetchall()


def status_recent_terminal_jobs(
    conn: Connection | Cursor,
    *,
    status_namespace: str,
    terminal_statuses: Sequence[str],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, status and status created_at. Reads no meta keys; also reads ref_tags and tags."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, t.value, rt.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND t.namespace = %s AND t.value = ANY(%s)
             ORDER BY rt.created_at DESC
             LIMIT %s
            """,
        (status_namespace, terminal_statuses, limit),
    ).fetchall()


def pending_structure_jobs(
    conn: Connection | Cursor, *, structure_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta, status and created_at. Reads meta job_type; returned meta supplies params.fidelity. Also reads ref_tags and tags."""
    return conn.execute(
        """
        SELECT r.ref_id, r.meta, t.value, r.created_at
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
         WHERE r.parent_id = %s
           AND r.kind = 'job'
           AND r.retired_at IS NULL
           AND r.meta->>'job_type' = 'struct_relax'
           AND t.value IN ('queued', 'running', 'failed')
         ORDER BY r.ref_id DESC
    """,
        (structure_id,),
    ).fetchall()


def lock_status_tag_job(conn: Connection | Cursor, *, job_id: int) -> None:
    """Lock the job while status tags change; returns nothing. Reads no meta keys."""
    conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    )


def status_job_chunk_heads(
    conn: Connection | Cursor, *, job_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, chunk_kind and latest text per summary/event kind for live jobs.
    Reads no meta keys; also reads chunks.
    """
    return conn.execute(
        """
                SELECT DISTINCT ON (c.ref_id, c.chunk_kind)
                       c.ref_id, c.chunk_kind, c.text
                  FROM chunks c
                 WHERE c.ref_id = ANY(%s)
                   AND c.chunk_kind IN ('job_summary', 'job_event')
                 ORDER BY c.ref_id, c.chunk_kind, c.ord DESC
                """,
        (job_ids,),
    ).fetchall()


def stopped_job_parent(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return parent_id for a nonretired job selected for stopping. Reads no meta keys."""
    return conn.execute(
        "SELECT parent_id FROM refs WHERE ref_id = %s AND retired_at IS NULL",
        (job_id,),
    ).fetchone()
