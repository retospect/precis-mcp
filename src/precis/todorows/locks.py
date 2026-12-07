"""Lock SQL on the caller's connection or cursor."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg import Connection, Cursor


def lock_records_in_order(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> None:
    """Lock the supplied records in ascending id order."""
    conn.execute(
        "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) ORDER BY ref_id FOR UPDATE",
        (ref_ids,),
    )


def claimed_open_meta_and_priority(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, claim_stamp: str
) -> tuple[Any, ...] | None:
    """Lock and recheck an open record with the supplied claim stamp."""
    return conn.execute(
        """
                SELECT r.meta, r.prio FROM refs r
                 WHERE r.ref_id = %s AND r.retired_at IS NULL
                   AND r.meta->'pipeline'->>'claimed_at' = %s
                   AND EXISTS (SELECT 1 FROM ref_tags rt
                                 JOIN tags t ON t.tag_id = rt.tag_id
                                WHERE rt.ref_id = r.ref_id
                                  AND t.namespace = 'STATUS'
                                  AND t.value = 'open')
                 FOR UPDATE
                """,
        (ref_id, claim_stamp),
    ).fetchone()


def claimed_meta_in_statuses(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_id: int,
    claim_stamp: str,
    statuses: list[str],
) -> tuple[Any, ...] | None:
    """Lock and recheck a claim stamp within the supplied status cohort."""
    return conn.execute(
        """
                SELECT r.meta FROM refs r
                 WHERE r.ref_id = %s AND r.retired_at IS NULL
                   AND r.meta->'pipeline'->>'claimed_at' = %s
                   AND EXISTS (SELECT 1 FROM ref_tags rt
                                 JOIN tags t ON t.tag_id = rt.tag_id
                                WHERE rt.ref_id = r.ref_id
                                  AND t.namespace = 'STATUS'
                                  AND t.value = ANY(%s))
                 FOR UPDATE
                """,
        (ref_id, claim_stamp, statuses),
    ).fetchone()


def claimed_meta(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, claim_stamp: str
) -> tuple[Any, ...] | None:
    """Lock and recheck a live record's claim stamp."""
    return conn.execute(
        """
                    SELECT r.meta FROM refs r
                     WHERE r.ref_id = %s AND r.retired_at IS NULL
                       AND r.meta->'pipeline'->>'claimed_at' = %s
                     FOR UPDATE
                    """,
        (ref_id, claim_stamp),
    ).fetchone()


def lock_record(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Lock the supplied record."""
    conn.execute("SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE", (ref_id,))


def live_open_ask_metadata(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_ids: list[int],
    ask_open_sql: str,
    fence_sql: str,
) -> list[tuple[Any, ...]]:
    """Lock and recheck live open asks, returning ids and metadata."""
    return conn.execute(
        f"""
        SELECT r.ref_id, r.meta FROM refs r
         WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL AND {ask_open_sql}
           AND {fence_sql}
         ORDER BY r.ref_id FOR UPDATE OF r
        """,
        (ref_ids,),
    ).fetchall()


def live_gate(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock and recheck a live record, returning its gate metadata."""
    return conn.execute(
        "SELECT meta->'gate' FROM refs "
        "WHERE ref_id = %s AND retired_at IS NULL FOR UPDATE",
        (ref_id,),
    ).fetchone()


def lock_record_marker(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Lock the supplied record without consuming its marker."""
    conn.execute(
        record_lock_sql(),
        (ref_id,),
    )


def live_todo_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock and recheck a live todo, returning a marker."""
    return conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s AND kind = 'todo' "
        "AND retired_at IS NULL FOR UPDATE",
        (ref_id,),
    ).fetchone()


def live_sha_gate_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, sha: str
) -> tuple[Any, ...] | None:
    """Lock and recheck a live SHA gate against the supplied SHA."""
    return conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s AND kind = 'todo' "
        "AND retired_at IS NULL AND meta->'gate'->>'kind' = 'sha-in-prod' "
        "AND meta->'gate'->'args'->>'sha' = %s FOR UPDATE",
        (ref_id, sha),
    ).fetchone()


def lock_record_markers(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> None:
    """Lock the supplied records without consuming their markers."""
    conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = ANY(%s) FOR UPDATE",
        (ref_ids,),
    )


def record_lock_sql() -> str:
    """Return the shared record-lock statement."""
    return "SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE"


def live_todo_resolution_and_ask(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock and recheck a live todo, reading its resolution and ask metadata."""
    return conn.execute(
        "SELECT resolved_at, meta->'ask' FROM refs WHERE ref_id = %s "
        "AND kind = 'todo' AND retired_at IS NULL FOR UPDATE",
        (ref_id,),
    ).fetchone()


def live_todo_resolution(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock and recheck a live todo, reading its resolution."""
    return conn.execute(
        "SELECT resolved_at FROM refs WHERE ref_id = %s "
        "AND kind = 'todo' AND retired_at IS NULL FOR UPDATE",
        (ref_id,),
    ).fetchone()


def live_record_no_key_update_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock and recheck a live record without blocking foreign-key checks."""
    return conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s AND retired_at IS NULL FOR NO KEY UPDATE",
        (ref_id,),
    ).fetchone()


def metadata(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock a record and read its metadata."""
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE", (ref_id,)
    ).fetchone()


def parked_todo_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, terminal_statuses: list[str]
) -> tuple[Any, ...] | None:
    """Lock and recheck a nonterminal todo parked without a final latch."""
    return conn.execute(
        """
            SELECT 1
              FROM refs r
             WHERE r.ref_id = %s
               AND r.kind = 'todo'
               AND r.retired_at IS NULL
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value LIKE 'child-failed:%%'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             FOR UPDATE OF r SKIP LOCKED
            """,
        (ref_id, terminal_statuses),
    ).fetchone()


def engine_mismatch_latched_todo(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_id: int,
    engine_version: str,
    terminal_statuses: list[str],
) -> tuple[Any, ...] | None:
    """Lock and recheck a final-latched todo with a different failure engine."""
    return conn.execute(
        """
            SELECT r.meta->>'parked_engine_version'
              FROM refs r
             WHERE r.ref_id = %s
               AND r.kind = 'todo'
               AND r.retired_at IS NULL
               AND r.meta ? 'parked_engine_version'
               AND r.meta->>'parked_engine_version' <> %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             FOR UPDATE OF r SKIP LOCKED
            """,
        (ref_id, engine_version, terminal_statuses),
    ).fetchone()


def recovery_park_rows(
    conn: Connection[Any] | Cursor[Any], *, probe_filter: str
) -> list[tuple[Any, ...]]:
    """Lock and recheck recovery parks, returning ids, halt metadata and tags."""
    return conn.execute(
        """
        SELECT r.ref_id, r.meta->'halt', t.value
          FROM refs r JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND t.namespace = 'OPEN'
           AND ((t.value = 'waiting-for:infra' AND r.meta->'halt'->>'class' = 'infra')
                OR (t.value = 'waiting-for:plan-repair'
                    AND r.meta->'halt'->>'class' = 'misconceived')
                OR (t.value LIKE 'waiting-for:outage-%%'
                    AND r.meta->'halt'->>'class' = 'infra'))
           AND NOT EXISTS (
               SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id
                WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'
                  AND s.value NOT IN ('open', 'doing')
           )
        """
        + probe_filter
        + """
         ORDER BY CASE WHEN t.value = 'waiting-for:infra' THEN 0
                       WHEN t.value = 'waiting-for:plan-repair' THEN 1 ELSE 2 END,
                  r.meta->'halt'->>'retry_at' NULLS LAST, r.ref_id
         LIMIT 200
         FOR UPDATE OF r SKIP LOCKED
        """,
    ).fetchall()


def halt_skip_locked(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock a record if available and read its halt metadata."""
    return conn.execute(
        "SELECT meta->'halt' FROM refs WHERE ref_id = %s FOR UPDATE SKIP LOCKED",
        (ref_id,),
    ).fetchone()


def live_todo_halt(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Lock and recheck a live todo, returning its halt metadata."""
    return conn.execute(
        "SELECT meta->'halt' FROM refs WHERE ref_id = %s AND kind = 'todo' "
        "AND retired_at IS NULL FOR UPDATE",
        (ref_id,),
    ).fetchone()


def due_deliverable_retry_todos(
    conn: Connection[Any] | Cursor[Any], *, retry_at_key: str, now: datetime
) -> list[tuple[Any, ...]]:
    """Lock due deliverable retry todos whose recurring parent is not paused."""
    return conn.execute(
        f"""
            SELECT c.ref_id, c.meta, p.ref_id, p.title,
                   p.meta->>'executor', p.meta->>'job_type', p.meta->'params'
              FROM refs c JOIN refs p ON p.ref_id = c.parent_id
             WHERE c.kind = 'todo' AND c.retired_at IS NULL
               AND p.retired_at IS NULL AND p.meta ? 'schedule'
               -- An operator-paused recurring stops its retries too.
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = p.ref_id AND t.namespace = 'STATUS'
                      AND t.value = 'paused'
               )
               AND c.meta ? '{retry_at_key}'
               AND (c.meta->>'{retry_at_key}')::timestamptz <= %s
             FOR UPDATE OF c SKIP LOCKED
            """,
        (now,),
    ).fetchall()


def eligible_recurring_todo(
    conn: Connection[Any] | Cursor[Any],
    *,
    is_one_shot_sql: str,
    one_shot_ineligible_statuses_sql: str,
    cron_ineligible_statuses_sql: str,
    ref_id: int,
    excluded_builtin: str,
) -> tuple[Any, ...] | None:
    """Lock and recheck a recurring todo, reading its schedule and last spawn."""
    return conn.execute(
        f"""
            SELECT r.ref_id,
                   r.title,
                   r.meta->'schedule' AS schedule,
                   r.meta->>'executor' AS executor,
                   r.meta->>'job_type' AS job_type,
                   r.meta->'params' AS params,
                   r.meta->'deliver' AS deliver,
                   (SELECT max(e.ts) FROM ref_events e
                     WHERE e.ref_id = r.ref_id
                       AND e.source = 'schedule'
                       AND e.event = 'spawn') AS last_tick
              FROM refs r
             WHERE r.ref_id = %s
               AND r.kind = 'todo'
               AND r.retired_at IS NULL
               AND r.meta ? 'schedule'
               AND COALESCE(r.meta->>'builtin', '') <> %s
               AND (
                     CASE WHEN {is_one_shot_sql} THEN
                       COALESCE(
                             (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                               WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                             'open'
                           ) NOT IN {one_shot_ineligible_statuses_sql}
                     ELSE
                       COALESCE(
                             (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                               WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                             'open'
                           ) NOT IN {cron_ineligible_statuses_sql}
                     END
                   )
             FOR UPDATE OF r SKIP LOCKED
            """,
        (ref_id, excluded_builtin),
    ).fetchone()


def live_builtin_todo(
    conn: Connection[Any] | Cursor[Any], *, builtin: str
) -> tuple[Any, ...] | None:
    """Lock and recheck the first live todo with the supplied builtin value."""
    return conn.execute(
        "SELECT ref_id FROM refs "
        "WHERE kind='todo' AND retired_at IS NULL "
        "AND meta->>'builtin' = %s LIMIT 1 FOR UPDATE",
        (builtin,),
    ).fetchone()
