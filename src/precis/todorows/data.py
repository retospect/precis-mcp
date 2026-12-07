"""Data SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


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


def stamp_expired_claims(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], claim_minutes: int
) -> list[tuple[Any, ...]]:
    """Stamp unclaimed or expired leases and return the claims won."""
    return conn.execute(
        """
            UPDATE refs r
               SET meta = jsonb_set(
                            r.meta, '{pipeline}',
                            coalesce(r.meta->'pipeline', '{}'::jsonb)
                            || jsonb_build_object(
                                'claimed_at',
                                to_char(now() AT TIME ZONE 'UTC',
                                        'YYYY-MM-DD"T"HH24:MI:SS"Z"')))
             WHERE r.ref_id = ANY(%s)
               AND r.retired_at IS NULL
               AND (r.meta->'pipeline'->>'claimed_at' IS NULL
                    OR (r.meta->'pipeline'->>'claimed_at')::timestamptz
                       < now() - %s * interval '1 minute')
            RETURNING r.ref_id, r.meta->'pipeline'->>'claimed_at'
            """,
        (ref_ids, claim_minutes),
    ).fetchall()


def replace_meta(
    conn: Connection[Any] | Cursor[Any], *, meta: dict[str, Any], ref_id: int
) -> None:
    """Replace a record's metadata."""
    conn.execute("UPDATE refs SET meta = %s WHERE ref_id = %s", (Jsonb(meta), ref_id))


def merge_meta(
    conn: Connection[Any] | Cursor[Any], *, meta_patch: dict[str, Any], ref_id: int
) -> None:
    """Merge top-level metadata keys into a record."""
    conn.execute(
        "UPDATE refs SET meta = coalesce(meta, '{}'::jsonb) || %s::jsonb "
        "WHERE ref_id = %s",
        (Jsonb(meta_patch), ref_id),
    )


def live_digest_asks(
    conn: Connection[Any] | Cursor[Any], *, digest: str, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read nonterminal digest asks and their gripe metadata key."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta->>'ask_of' FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.meta->>'digest' = %s
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             ORDER BY r.ref_id DESC
            """,
        (digest, terminal_statuses),
    ).fetchall()


def fix_of(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's fix metadata value."""
    return conn.execute(
        "SELECT meta->'fix' FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()
