"""Job-row held SQL on the caller's connection and transaction."""

from collections.abc import Sequence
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


def freed_lane(
    conn: Connection | Cursor,
    *,
    job_id: int,
    job_type: str,
    terminal_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Return lane. Reads meta keys: lane, job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
        SELECT r.meta->>'lane'
          FROM refs r
         WHERE r.ref_id = %s
           AND r.kind = 'job'
           AND r.meta->>'job_type' = %s
           AND r.meta ? 'lane'
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS'
                    AND t.value = ANY(%s)
               )
        """,
        (job_id, job_type, terminal_statuses),
    ).fetchone()


def factory_signal_rows(
    conn: Connection | Cursor, *, ref_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, created_at, max tag created_at, max chunk created_at, max event ts. Reads meta keys: none. Also reads chunks, ref_events, ref_tags, refs, tags."""
    return conn.execute(
        """
            SELECT r.ref_id, r.created_at,
                   (SELECT max(rt.created_at) FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND (r.kind = 'job' OR t.namespace <> 'OPEN'
                            OR t.value NOT LIKE 'rescue:%%')),
                   (SELECT max(c.created_at) FROM chunks c
                     WHERE c.ref_id = r.ref_id
                       AND (r.kind = 'job'
                            OR c.chunk_kind
                               NOT IN ('todo_comment', 'gripe_comment')
                            OR c.text NOT LIKE 'rescue:%%')),
                   (SELECT max(e.ts) FROM ref_events e
                     WHERE e.ref_id = r.ref_id)
              FROM refs r WHERE r.ref_id = ANY(%s)
            """,
        (ref_ids,),
    ).fetchall()


def reviewed_job_row(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return status, meta (including finished_at), status created_at. Reads meta keys: none. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
                SELECT (SELECT t.value
                          FROM ref_tags rt JOIN tags t USING (tag_id)
                         WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1),
                       r.meta,
                       (SELECT rt.created_at
                          FROM ref_tags rt JOIN tags t USING (tag_id)
                         WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1)
                  FROM refs r
                 WHERE r.kind = 'job' AND r.ref_id = %s
                """,
        (job_id,),
    ).fetchone()


def repo_lease_job_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta. Reads meta keys: none. Also reads refs."""
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s AND kind = 'job'",
        (job_id,),
    ).fetchone()


def job_transcript(conn: Connection | Cursor, *, job_id: int) -> tuple[Any, ...] | None:
    """Return transcript. Reads meta keys: transcript. Also reads refs."""
    return conn.execute(
        "SELECT meta->>'transcript' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def wanted_repo(
    conn: Connection | Cursor, *, want_key: str, job_id: int
) -> tuple[Any, ...] | None:
    """Return repository named by the supplied repo_lease_wanted meta key.
    Reads meta[want_key].repo. Also reads refs.
    """
    return conn.execute(
        "SELECT meta -> %s ->> 'repo' FROM refs WHERE ref_id = %s",
        (want_key, job_id),
    ).fetchone()
