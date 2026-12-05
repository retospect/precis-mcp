"""Job-row history ops SQL on the caller's connection and transaction."""

from typing import Any, cast

from psycopg import Connection, Cursor


def embed_mints_in_window(
    conn: Connection | Cursor,
    *,
    job_type: str,
    window_hours: float,
    targeted_embed_sql: str,
) -> tuple[Any, ...] | None:
    """Return count. Reads meta keys: job_type."""
    return conn.execute(
        "SELECT count(*) FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = %(jt)s "
        f"AND NOT {targeted_embed_sql} "
        "AND created_at > now() - (%(w)s || ' hours')::interval",
        {"jt": job_type, "w": window_hours},
    ).fetchone()


def queued_embed_jobs(
    conn: Connection | Cursor, *, job_type: str, targeted_embed_sql: str
) -> tuple[Any, ...] | None:
    """Return count, min created_at. Reads meta keys: job_type."""
    return conn.execute(
        f"""
        SELECT count(*), min(r.created_at)
          FROM refs r
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'job_type' = %(jt)s
           AND NOT {targeted_embed_sql}
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS' AND t.value = 'queued'
               )
        """,
        {"jt": job_type},
    ).fetchone()


def embed_job_status_counts(
    conn: Connection | Cursor,
    *,
    job_type: str,
    window_hours: float,
    targeted_embed_sql: str,
) -> tuple[Any, ...] | None:
    """Return running count, succeeded count, failed count. Reads meta keys: job_type."""
    return conn.execute(
        f"""
        SELECT
            count(*) FILTER (WHERE t.value = 'running')::int,
            count(*) FILTER (
                WHERE t.value = 'succeeded'
                  AND rt.created_at > now() - (%(w)s || ' hours')::interval
            )::int,
            count(*) FILTER (
                WHERE t.value = 'failed'
                  AND rt.created_at > now() - (%(w)s || ' hours')::interval
            )::int
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'job_type' = %(jt)s
           AND NOT {targeted_embed_sql}
           AND t.namespace = 'STATUS'
        """,
        {"jt": job_type, "w": window_hours},
    ).fetchone()


def latest_embed_error(
    conn: Connection | Cursor,
    *,
    job_type: str,
    window_hours: float,
    targeted_embed_sql: str,
) -> tuple[Any, ...] | None:
    """Return job_event text. Reads meta keys: job_type."""
    return conn.execute(
        f"""
            SELECT c.text
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
              LEFT JOIN chunks c
                     ON c.ref_id = r.ref_id AND c.chunk_kind = 'job_event'
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = %(jt)s
               AND NOT {targeted_embed_sql}
               AND t.namespace = 'STATUS' AND t.value = 'failed'
               AND rt.created_at > now() - (%(w)s || ' hours')::interval
             ORDER BY rt.created_at DESC, c.ord DESC
             LIMIT 1
            """,
        {"jt": job_type, "w": window_hours},
    ).fetchone()


def latest_garden_run(conn: Connection | Cursor) -> tuple[Any, ...] | None:
    """Return ref_id, created_at, status. Reads meta keys: job_type.

    Decides: newest garden run, from finished jobs; on an empty table: never
    """
    return conn.execute(
        "SELECT r.ref_id, r.created_at, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
        "    LIMIT 1) "
        "FROM refs r WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "  AND r.meta->>'job_type' = 'graph_garden' "
        "ORDER BY r.ref_id DESC LIMIT 1"
    ).fetchone()


def last_card_forge_success(conn: Connection | Cursor) -> tuple[Any, ...] | None:
    """Return max successful STATUS created_at. Reads meta keys: job_type.

    Decides: age of the last success, from finished jobs; on an empty table: never
    """
    return conn.execute(
        """
        SELECT max(rt.created_at)
          FROM refs j
          JOIN ref_tags rt ON rt.ref_id = j.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE j.kind = 'job' AND j.retired_at IS NULL
           AND j.meta->>'job_type' = 'card_forge'
           AND t.namespace = 'STATUS' AND t.value = 'succeeded'
    """
    ).fetchone()


def agent_completion_counts(conn: Connection | Cursor) -> tuple[Any, ...]:
    """Return ok_n, failed_n. Reads meta keys: executor."""
    return cast(
        tuple[Any, ...],
        conn.execute(
            """
        SELECT
            count(*) FILTER (WHERE t.value = 'succeeded')::int AS ok_n,
            count(*) FILTER (WHERE t.value = 'failed')::int    AS failed_n
          FROM refs j
          JOIN ref_tags rt ON rt.ref_id = j.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE j.kind = 'job' AND j.retired_at IS NULL
           AND j.meta->>'executor' = 'claude_inproc'
           AND t.namespace = 'STATUS' AND t.value IN ('succeeded', 'failed')
           AND rt.created_at > now() - interval '6 hours'
    """
        ).fetchone(),
    )
