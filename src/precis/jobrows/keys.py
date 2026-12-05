"""Job-row keys SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def record_build_signal(
    conn: Connection | Cursor,
    *,
    signal_key: str,
    existing_signal_key: str,
    signal_kind: str,
    payload_json: str,
    job_id: int,
) -> None:
    """Merge a signal into the supplied build-signal meta key. Reads and writes that key
    (build_signal at the caller).
    """
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(meta, ARRAY[%s::text], "
        "COALESCE(meta->(%s::text), '{}'::jsonb) "
        "|| jsonb_build_object(%s::text, %s::jsonb)) "
        "WHERE ref_id = %s AND kind = 'job'",
        (signal_key, existing_signal_key, signal_kind, payload_json, job_id),
    )


def mark_detached_orphan_reaped(
    conn: Connection | Cursor,
    *,
    stamp: Jsonb,
    job_id: int,
    executor: str,
    handle: Jsonb,
    host: str | None,
    terminal_statuses: Sequence[str],
    require_grace: bool,
    grace_seconds: float,
) -> tuple[Any, ...] | None:
    """Claim a detached orphan by stamping detached_orphan_reaped. Reads executor,
    detached_orphan_reaped, detached_orphan_skipped, compute_handle_released,
    compute_handle, params.target_node and finished_at.
    """
    return conn.execute(
        """
        UPDATE refs r
           SET meta = meta || jsonb_build_object('detached_orphan_reaped', %s::jsonb)
         WHERE r.ref_id = %s
           AND r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'executor' = %s
           AND NOT (r.meta ? 'detached_orphan_reaped')
           AND NOT (r.meta ? 'detached_orphan_skipped')
           AND r.meta->>'compute_handle_released' IS DISTINCT FROM 'true'
           AND r.meta->'compute_handle' = %s::jsonb
           AND r.meta->'params'->>'target_node' = %s
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS' AND t.value = ANY(%s)
                    AND (NOT %s OR
                         rt.created_at < now() - make_interval(secs => %s))
               )
         RETURNING r.ref_id, r.meta ? 'finished_at'
        """,
        (
            stamp,
            job_id,
            executor,
            handle,
            host,
            terminal_statuses,
            require_grace,
            grace_seconds,
        ),
    ).fetchone()


def rebalance_stuck_band(
    conn: Connection | Cursor,
    *,
    priority: int,
    job_type: str,
    params_pass: str | None,
    pass_clause: str,
) -> None:
    """Set the priority of queued jobs in a type and optional pass. Reads job_type and
    params.pass when filtered; writes no meta keys.
    """
    conn.execute(
        f"""
            UPDATE refs r
               SET prio = %s
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = %s
               {pass_clause}
               AND r.prio IS DISTINCT FROM %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value = 'queued'
                   )
            """,
        (
            priority,
            job_type,
            *((params_pass,) if params_pass is not None else ()),
            priority,
        ),
    )


def drop_old_transcripts(conn: Connection | Cursor, *, age: str) -> int:
    """Drop old job transcripts. Reads and removes transcript and transcript_raw."""
    return conn.execute(
        "UPDATE refs SET meta = meta - 'transcript' - 'transcript_raw' "
        "WHERE kind = 'job' AND (meta ? 'transcript' OR meta ? 'transcript_raw') "
        "  AND created_at < now() - %s::interval",
        (age,),
    ).rowcount


def advance_retry_cancel_floor(
    conn: Connection | Cursor,
    *,
    floor_key: str,
    job_id: int,
    parent_id: int,
    type_key: str,
    comparison_key: str,
    floor_job_id: int,
) -> None:
    """Advance a retry's cancellation floor on its parent row without regression. Reads and
    writes the supplied floor key; this statement targets the parent, not the job.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || jsonb_build_object(%s::text, %s::bigint) "
        "WHERE ref_id = %s AND (jsonb_typeof(meta->%s::text) IS DISTINCT "
        "FROM 'number' OR meta->%s::text < to_jsonb(%s::bigint))",
        (floor_key, job_id, parent_id, type_key, comparison_key, floor_job_id),
    )


def reset_retry_parent_budget(conn: Connection | Cursor, *, parent_id: int) -> None:
    """Clear a retry parent's autonomous retry budget. Reads existing meta and removes
    unpark_attempts and last_parked_at; the target is the parent, not the job.
    """
    conn.execute(
        "UPDATE refs "
        "   SET meta = meta - 'unpark_attempts' - 'last_parked_at' "
        " WHERE ref_id = %s",
        (parent_id,),
    )


def mark_detached_orphan_skipped(
    conn: Connection | Cursor, *, stamp: Jsonb, job_id: int
) -> None:
    """Replace a provisional reaped stamp with a skipped-cleanup stamp. Reads existing
    meta; removes detached_orphan_reaped and writes detached_orphan_skipped.
    """
    conn.execute(
        "UPDATE refs SET meta = (meta - 'detached_orphan_reaped') || "
        "jsonb_build_object('detached_orphan_skipped', %s::jsonb) WHERE ref_id = %s",
        (stamp, job_id),
    )


def mark_review_minted(conn: Connection | Cursor, *, job_id: int) -> None:
    """Mark that a review was minted for this run. Reads outcome and writes
    outcome.review.minted.
    """
    conn.execute(
        """
            UPDATE refs SET meta = jsonb_set(
                meta, '{outcome,review,minted}', 'true'::jsonb)
             WHERE ref_id = %s
            """,
        (job_id,),
    )


def drop_old_assembled_context(conn: Connection | Cursor, *, age: str) -> int:
    """Drop old assembled contexts from jobs and memories. Reads and removes
    assembled_context and assembled_context_at; the original mixed-kind scope is
    preserved.
    """
    return conn.execute(
        "UPDATE refs SET meta = meta - 'assembled_context' - 'assembled_context_at' "
        "WHERE kind IN ('job', 'memory') "
        "  AND (meta ? 'assembled_context' OR meta ? 'assembled_context_at') "
        "  AND created_at < now() - %s::interval",
        (age,),
    ).rowcount


def merge_meta(conn: Connection | Cursor, *, fields: Jsonb, job_id: int) -> None:
    """Merge the prepared, sanitized fields into a job's meta. Reads existing meta and
    writes the supplied top-level keys.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
        (fields, job_id),
    )


def record_verdict(
    conn: Connection | Cursor, *, payload_json: str, job_id: int
) -> None:
    """Replace a run's stored verdict. Reads existing meta and writes verdict."""
    conn.execute(
        "UPDATE refs SET meta = jsonb_set(meta, '{verdict}', %s::jsonb) "
        "WHERE ref_id = %s",
        (payload_json, job_id),
    )
