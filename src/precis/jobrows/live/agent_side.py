"""Job-row live agent_side SQL on the caller's connection and transaction."""

from typing import Any

from psycopg import Connection, Cursor


def running_sandboxes(
    conn: Connection | Cursor, *, executor: str, host: str | None, running_status: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads meta keys: executor, params, target_node."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'executor' = %s
               AND r.meta ? 'container'
               AND (r.meta->'params'->>'target_node') IS NOT DISTINCT FROM %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value = %s
                   )
             ORDER BY r.ref_id
            """,
        (executor, host, running_status),
    ).fetchall()


def running_devin_jobs(
    conn: Connection | Cursor, *, executor: str, host: str | None, running_status: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads meta keys: executor, lease_host."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'executor' = %s
               AND r.meta ? 'devin_session_id'
               AND (r.meta->>'lease_host') IS NOT DISTINCT FROM %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value = %s
                   )
             ORDER BY r.ref_id
            """,
        (executor, host, running_status),
    ).fetchall()


def sandbox_stage_state(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta and status for the staging job. Returns the whole meta object, including
    staging state; also reads ref_tags and tags.
    """
    return conn.execute(
        "SELECT r.meta, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) "
        "FROM refs r WHERE r.ref_id = %s",
        (job_id,),
    ).fetchone()
