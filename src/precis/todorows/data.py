"""Data SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


def workspace_roots(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str, p_visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Read workspace metadata where a todo's workspace differs from its parent."""
    return conn.execute(f"""
            SELECT r.ref_id, r.title,
                   r.meta->'workspace'->>'path'    AS path,
                   r.meta->'workspace'->>'format'  AS format,
                   r.meta->'workspace'->>'brief'   AS brief
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND r.meta->'workspace'->>'path' IS NOT NULL
               AND (
                   r.parent_id IS NULL
                   OR (SELECT p.meta->'workspace'->>'path' FROM refs p
                         WHERE p.ref_id = r.parent_id AND {p_visibility_sql})
                      IS DISTINCT FROM r.meta->'workspace'->>'path'
               )
             ORDER BY r.ref_id
            """).fetchall()


def scheduled_records(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Read schedules, delivery targets and last ticks of nonbuiltin todos."""
    return conn.execute(f"""
            SELECT r.ref_id, r.title,
                   COALESCE(r.meta->'schedule'->>'cron',
                            'at:' || (r.meta->'schedule'->>'at')) AS cron,
                   r.meta->'deliver'->>'target' AS deliver,
                   (SELECT max(e.ts)::text FROM ref_events e
                     WHERE e.ref_id = r.ref_id
                       AND e.source = 'schedule'
                       AND e.event IN ('spawn', 'deliver')) AS last_tick
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND (r.meta ? 'schedule')
               AND (r.meta->>'builtin') IS NULL
             ORDER BY r.ref_id
            """).fetchall()


def authority_facets(
    conn: Connection[Any] | Cursor[Any],
    *,
    rotation_root_key: str,
    worker_mintable_key: str,
    ref_id: int,
) -> tuple[Any, ...] | None:
    """Read rotation-root and worker-mintable booleans by their meta keys."""
    return conn.execute(
        """
            SELECT COALESCE((meta->>%s)::boolean, false) AS rotation_root,
                   COALESCE((meta->>%s)::boolean, true) AS worker_mintable
              FROM refs WHERE ref_id = %s
            """,
        (rotation_root_key, worker_mintable_key, ref_id),
    ).fetchone()


def builtin_of(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read the builtin meta value without interpreting it."""
    return conn.execute(
        "SELECT meta->>'builtin' FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()
