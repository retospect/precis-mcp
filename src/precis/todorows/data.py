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


def merge_metadata(
    conn: Connection[Any] | Cursor[Any], *, meta_patch: dict[str, Any], ref_id: int
) -> None:
    """Merge top-level metadata keys into a record."""
    conn.execute(
        "UPDATE refs SET meta = COALESCE(meta, '{}'::jsonb) "
        "|| %s::jsonb WHERE ref_id = %s",
        (Jsonb(meta_patch), ref_id),
    )


def remove_until(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove a record's until metadata key."""
    conn.execute("UPDATE refs SET meta = meta - 'until' WHERE ref_id = %s", (ref_id,))


def hidden_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's hidden comment ordinals."""
    return conn.execute(
        "SELECT COALESCE(r.meta->'hidden_comments', '[]'::jsonb) "
        "FROM refs r WHERE r.ref_id = %s",
        (ref_id,),
    ).fetchone()


def parked_and_hold_tags(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read parked metadata, status values and hold-related tags."""
    return conn.execute(
        """
        SELECT r.ref_id, r.meta->'parked',
               (SELECT string_agg(t.value, ', ' ORDER BY t.value)
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'),
               (SELECT string_agg(t.value, ', ' ORDER BY t.value)
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                   AND (t.value LIKE 'rescue:%%' OR t.value LIKE 'child-failed:%%'
                        OR t.value LIKE 'waiting-for:%%' OR t.value LIKE 'hold:%%'
                        OR t.value = 'halt'))
          FROM refs r WHERE r.ref_id = ANY(%s) ORDER BY r.ref_id
        """,
        (ref_ids,),
    ).fetchall()


def claim_records_missing_parents(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], claim_minutes: int
) -> list[tuple[Any, ...]]:
    """Claim expired leases on records missing duplicate parents and return ids."""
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
           AND NOT (r.meta ? 'dup_parents')
           AND (r.meta->'pipeline'->>'claimed_at' IS NULL
                OR (r.meta->'pipeline'->>'claimed_at')::timestamptz
                   < now() - %s * interval '1 minute')
        RETURNING r.ref_id
        """,
        (ref_ids, claim_minutes),
    ).fetchall()


def set_duplicate_parents(
    conn: Connection[Any] | Cursor[Any],
    *,
    parents: list[dict[str, Any]],
    ref_id: int,
    drop_lease_sql: str,
) -> None:
    """Set duplicate-parent metadata while dropping the pipeline lease."""
    conn.execute(
        f"""
        UPDATE refs
           SET meta = ({drop_lease_sql})
                      || jsonb_build_object('dup_parents', %s::jsonb)
         WHERE ref_id = %s AND retired_at IS NULL
        """,
        (Jsonb(parents), ref_id),
    )


def release_pipeline_claim(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, drop_lease_sql: str
) -> None:
    """Drop the pipeline lease from a record's metadata."""
    conn.execute(
        f"UPDATE refs SET meta = {drop_lease_sql} WHERE ref_id = %s", (ref_id,)
    )


def live_alias_pairs_matching(
    conn: Connection[Any] | Cursor[Any], *, wanted: list[str]
) -> list[tuple[Any, ...]]:
    """Read live alias pairs matching the supplied handles."""
    return conn.execute(
        "SELECT meta->'alias'->>'a', meta->'alias'->>'b' FROM refs "
        "WHERE kind = 'alias' AND retired_at IS NULL "
        "AND (meta->'alias'->>'expires_at' IS NULL "
        "     OR (meta->'alias'->>'expires_at')::timestamptz > now()) "
        "AND (lower(meta->'alias'->>'a') = ANY(%s) "
        "     OR lower(meta->'alias'->>'b') = ANY(%s))",
        (wanted, wanted),
    ).fetchall()


def alias_pairs_with_liveness(
    conn: Connection[Any] | Cursor[Any],
) -> list[tuple[Any, ...]]:
    """Read alias pairs, liveness flags and code-anchor key presence."""
    return conn.execute(
        "SELECT meta->'alias'->>'a', meta->'alias'->>'b', "
        "(retired_at IS NULL "
        " AND (meta->'alias'->>'expires_at' IS NULL "
        "      OR (meta->'alias'->>'expires_at')::timestamptz > now())) "
        "AS live, meta ? 'code_anchor' "
        "FROM refs WHERE kind = 'alias'"
    ).fetchall()


def workspace(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's workspace metadata."""
    return conn.execute(
        "SELECT meta->'workspace' FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()


def remove_llm_tier(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove the llm_tier metadata key and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'llm_tier', "
        "updated_at = now() WHERE ref_id = %s",
        (ref_id,),
    )


def remove_params(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove the params metadata key and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = meta - 'params', updated_at = now() WHERE ref_id = %s",
        (ref_id,),
    )


def remove_meta_key(
    conn: Connection[Any] | Cursor[Any], *, key: str, ref_id: int
) -> None:
    """Remove the supplied metadata key and stamp the update time."""
    conn.execute(
        "UPDATE refs SET meta = meta - %s::text, updated_at = now() WHERE ref_id = %s",
        (key, ref_id),
    )


def set_hidden_comments(
    conn: Connection[Any] | Cursor[Any], *, number: int, ref_id: int, operation_sql: str
) -> None:
    """Update hidden comment ordinals using the supplied operation."""
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(COALESCE(meta, '{}'::jsonb), "
        f"'{{hidden_comments}}', {operation_sql}), updated_at = now() WHERE ref_id = %s",
        (number, ref_id),
    )
