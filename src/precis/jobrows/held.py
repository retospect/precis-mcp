"""Job-row held SQL on the caller's connection and transaction."""

from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def job_status(conn: Connection | Cursor, *, job_id: int) -> tuple[Any, ...] | None:
    """Return status. Reads meta keys: none."""
    return conn.execute(
        """
            SELECT t.value
              FROM refs r
              LEFT JOIN ref_tags rt ON rt.ref_id = r.ref_id
              LEFT JOIN tags t
                     ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
             WHERE r.ref_id = %s
               AND r.kind = 'job'
               AND r.retired_at IS NULL
             LIMIT 1
            """,
        (job_id,),
    ).fetchone()


def lock_legacy_deadline_owner(
    conn: Connection | Cursor,
    *,
    job_id: int,
    executor: str,
    host: str,
    handle: Jsonb,
    running_status: str,
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta keys: executor, params, target_node, compute_handle, compute_handle_released."""
    return conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.ref_id = %s AND r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'executor' = %s
           AND r.meta->'params'->>'target_node' = %s
           AND r.meta->'compute_handle' = %s::jsonb
           AND r.meta->>'compute_handle_released' IS DISTINCT FROM 'true'
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS' AND t.value = %s
               )
         FOR UPDATE OF r NOWAIT
        """,
        (job_id, executor, host, handle, running_status),
    ).fetchone()


def lock_memory_triage_job(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return job_type. Reads meta keys: job_type."""
    return conn.execute(
        "SELECT meta->>'job_type' FROM refs WHERE ref_id = %s "
        "AND kind = 'job' AND retired_at IS NULL FOR UPDATE",
        (job_id,),
    ).fetchone()
