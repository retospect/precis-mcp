"""Job-row transition SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def wake_lane_waiter(
    conn: Connection | Cursor, *, now: int, job_type: str, lane: str, why_pattern: str
) -> tuple[Any, ...] | None:
    """Advance one lane waiter's wake time and stamp lane_woken. Reads job_type, lane_wait
    and wake_when; writes wake_when.payload.ts and lane_woken.
    """
    return conn.execute(
        """
        UPDATE refs SET meta = jsonb_set(
                   jsonb_set(meta, '{wake_when,payload,ts}', to_jsonb(%(ts)s::bigint)),
                   '{lane_woken}', 'true')
         WHERE ref_id = (
               SELECT r.ref_id
                 FROM refs r
                WHERE r.kind = 'job'
                  AND r.retired_at IS NULL
                  AND r.meta->>'job_type' = %(job_type)s
                  AND r.meta->'lane_wait' ? %(lane)s
                  AND r.meta->'wake_when'->'payload'->>'why' LIKE %(why)s
                  AND r.meta->'wake_when'->>'kind' = 'at_time'
                  AND (r.meta->'wake_when'->'payload'->>'ts')::bigint > %(ts)s
                  AND EXISTS (
                        SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                         WHERE rt.ref_id = r.ref_id
                           AND t.namespace = 'STATUS'
                           AND t.value = 'waiting_time'
                      )
                ORDER BY r.ref_id
                LIMIT 1
                  FOR UPDATE OF r SKIP LOCKED
           )
        RETURNING ref_id
        """,
        {"ts": now, "job_type": job_type, "lane": lane, "why": why_pattern},
    ).fetchone()


def fail_orphaned_loop(
    conn: Connection | Cursor,
    *,
    idem_key: str,
    lease_grace: str,
    chunk_grace: str,
    excluded_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Lock a coordinator loop with an expired lease for failure. Reads idem_key, executor
    and lease_until; writes no meta keys.
    """
    return conn.execute(
        """
                SELECT r.ref_id, r.meta->>'lease_until' AS lease_until,
                       (SELECT MAX(c.created_at) FROM chunks c
                         WHERE c.ref_id = r.ref_id) AS last_chunk_at
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.retired_at IS NULL
                   AND r.meta->>'idem_key' = %s
                   AND r.meta->>'executor' = 'coordinator'
                   AND (r.meta->>'lease_until') IS NOT NULL
                   AND (r.meta->>'lease_until')::timestamptz < now() - %s::interval
                   AND NOT EXISTS (
                         SELECT 1 FROM chunks c
                          WHERE c.ref_id = r.ref_id
                            AND c.created_at > now() - %s::interval
                       )
                   AND NOT EXISTS (
                         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                          WHERE rt.ref_id = r.ref_id
                            AND t.namespace = 'STATUS'
                            AND t.value = ANY(%s)
                       )
                 ORDER BY r.ref_id DESC
                 LIMIT 1
                   FOR UPDATE OF r SKIP LOCKED
                """,
        (idem_key, lease_grace, chunk_grace, excluded_statuses),
    ).fetchone()


def fail_loop_on_dead_node(
    conn: Connection | Cursor,
    *,
    idem_key: str,
    grace: str,
    terminal_statuses: Sequence[str],
    processes: Sequence[str],
    silence: str,
) -> tuple[Any, ...] | None:
    """Lock an unleased coordinator loop pinned to a silent node for failure. Reads
    idem_key, executor, lease_until and params.target_node; writes no meta keys.
    """
    return conn.execute(
        """
                SELECT r.ref_id, r.meta->'params'->>'target_node' AS target_node
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.retired_at IS NULL
                   AND r.meta->>'idem_key' = %(idem)s
                   AND r.meta->>'executor' = 'coordinator'
                   AND (r.meta->>'lease_until') IS NULL
                   AND (r.meta->'params'->>'target_node') IS NOT NULL
                   AND r.created_at < now() - %(grace)s::interval
                   AND NOT EXISTS (
                         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                          WHERE rt.ref_id = r.ref_id
                            AND t.namespace = 'STATUS'
                            AND t.value = ANY(%(terminal)s)
                       )
                   AND NOT EXISTS (
                         SELECT 1 FROM worker_logs wl
                          WHERE wl.host = r.meta->'params'->>'target_node'
                            AND wl.process = ANY(%(procs)s)
                            AND wl.ts > now() - %(silence)s::interval
                       )
                   AND NOT EXISTS (
                         SELECT 1 FROM host_heartbeat hh
                          WHERE hh.host = r.meta->'params'->>'target_node'
                            AND hh.ts > now() - interval '3 minutes'
                       )
                 ORDER BY r.ref_id DESC
                 LIMIT 1
                   FOR UPDATE OF r SKIP LOCKED
                """,
        {
            "idem": idem_key,
            "grace": grace,
            "terminal": terminal_statuses,
            "procs": processes,
            "silence": silence,
        },
    ).fetchone()


def supersede_stale_doctor_ticks(
    conn: Connection | Cursor,
    *,
    idem_key: str,
    nonterminal_statuses: Sequence[str],
    grace: str,
) -> list[tuple[Any, ...]]:
    """Lock older nonterminal doctor ticks for cancellation. Reads job_type and idem_key;
    writes no meta keys.
    """
    return conn.execute(
        """
        SELECT r.ref_id
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'job_type' = 'doctor_tick'
           AND r.meta->>'idem_key' LIKE 'doctor:%%'
           AND r.meta->>'idem_key' <> %s
           AND t.namespace = 'STATUS' AND t.value = ANY(%s)
           AND rt.created_at < now() - %s::interval
         ORDER BY r.ref_id
           FOR UPDATE OF r SKIP LOCKED
        """,
        (idem_key, nonterminal_statuses, grace),
    ).fetchall()


def fail_orphan_on_dead_node(
    conn: Connection | Cursor,
    *,
    job_id: int,
    grace: str,
    host: str,
    processes: Sequence[str],
    silence: str,
) -> tuple[Any, ...] | None:
    """Lock an expired running job pinned to a dead node for failure. Reads executor,
    lease_until and params.target_node; writes no meta keys.
    """
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.ref_id = %(ref_id)s
               AND r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'running'
               AND r.meta->>'executor' = 'ssh_node'
               AND (r.meta->>'lease_until') IS NOT NULL
               AND (r.meta->>'lease_until')::timestamptz < now() - %(grace)s::interval
               AND (r.meta->'params'->>'target_node') = %(node)s
               AND NOT EXISTS (
                     SELECT 1 FROM worker_logs wl
                      WHERE wl.host = %(node)s
                        AND wl.process = ANY(%(procs)s)
                        AND wl.ts > now() - %(silence)s::interval
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM host_heartbeat hh
                      WHERE hh.host = %(node)s
                        AND hh.ts > now() - interval '3 minutes'
                   )
             FOR UPDATE OF r SKIP LOCKED
            """,
        {
            "ref_id": job_id,
            "grace": grace,
            "node": host,
            "procs": processes,
            "silence": silence,
        },
    ).fetchone()


def fail_queued_on_dead_node(
    conn: Connection | Cursor,
    *,
    job_id: int,
    grace: str,
    host: str,
    processes: Sequence[str],
    silence: str,
    claimable_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Lock an old unleased job pinned to a dead node for failure. Reads lease_until and
    params.target_node; writes no meta keys.
    """
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.ref_id = %(ref_id)s
               AND r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = ANY(%(claimable)s)
               AND (r.meta->>'lease_until') IS NULL
               AND (r.meta->'params'->>'target_node') = %(node)s
               AND r.created_at < now() - %(grace)s::interval
               AND NOT EXISTS (
                     SELECT 1 FROM worker_logs wl
                      WHERE wl.host = %(node)s
                        AND wl.process = ANY(%(procs)s)
                        AND wl.ts > now() - %(silence)s::interval
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM host_heartbeat hh
                      WHERE hh.host = %(node)s
                        AND hh.ts > now() - interval '3 minutes'
                   )
             FOR UPDATE OF r SKIP LOCKED
            """,
        {
            "ref_id": job_id,
            "grace": grace,
            "node": host,
            "procs": processes,
            "silence": silence,
            "claimable": claimable_statuses,
        },
    ).fetchone()


def reap_overqueued(
    conn: Connection | Cursor,
    *,
    claimable_statuses: Sequence[str],
    job_types: Sequence[str],
    oldest_seconds: float,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Lock queued jobs exceeding their type's queue TTL for failure. Reads job_type;
    writes no meta keys.
    """
    return conn.execute(
        """
            SELECT r.ref_id, r.meta->>'job_type' AS jt
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = ANY(%s)
               AND r.meta->>'job_type' = ANY(%s)
               AND rt.created_at < now() - make_interval(secs => %s)
             ORDER BY r.ref_id
             LIMIT %s
               FOR UPDATE OF r SKIP LOCKED
            """,
        (claimable_statuses, job_types, oldest_seconds, limit),
    ).fetchall()


def fail_off_lane(
    conn: Connection | Cursor,
    *,
    job_id: int,
    status: str,
    host: str,
    executor: str,
    running_grace_seconds: float,
    claimable_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Lock a still-eligible off-lane job for failure. Reads params.target_node, executor
    and lease_until; writes no meta keys.
    """
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.ref_id = %(ref_id)s
               AND r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = %(status)s
               AND r.meta->'params'->>'target_node' = %(node)s
               AND r.meta->>'executor' = %(executor)s
               AND (
                    t.value = ANY(%(claimable)s)
                 OR (r.meta->>'lease_until')::timestamptz
                      < now() - make_interval(secs => %(rgrace)s)
               )
             FOR UPDATE OF r SKIP LOCKED
            """,
        {
            "ref_id": job_id,
            "status": status,
            "node": host,
            "executor": executor,
            "rgrace": running_grace_seconds,
            "claimable": claimable_statuses,
        },
    ).fetchone()


def fail_expired_running(
    conn: Connection | Cursor, *, job_id: int, grace: str
) -> tuple[Any, ...] | None:
    """Lock an expired non-detached running job for failure. Reads executor and
    lease_until; writes no meta keys.
    """
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.ref_id = %s
               AND r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'running'
               AND (r.meta->>'executor') IS DISTINCT FROM 'ssh_node'
               AND rt.created_at < now() - %s::interval
               AND (
                    (r.meta->>'lease_until') IS NULL
                 OR (r.meta->>'lease_until')::timestamptz < now()
               )
             FOR UPDATE OF r SKIP LOCKED
            """,
        (job_id, grace),
    ).fetchone()


def wake_children_done(
    conn: Connection | Cursor, *, status_namespace: str, waiting_status: str, limit: int
) -> list[tuple[Any, ...]]:
    """Lock waiting jobs whose children have all settled. Reads wake_when; writes no meta
    keys.
    """
    return conn.execute(
        """
        SELECT r.ref_id
          FROM refs r
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s
                    AND t.value = %s
               )
           AND r.meta->'wake_when'->>'kind' = 'children_done'
           AND NOT EXISTS (
                 SELECT 1
                   FROM refs c
                   JOIN jsonb_array_elements_text(
                            r.meta->'wake_when'->'payload'->'child_job_ids'
                        ) AS child_id_text(child_id) ON true
                  WHERE c.ref_id = child_id_text.child_id::bigint
                    AND c.kind = 'job'
                    AND c.retired_at IS NULL
                    AND COALESCE(
                          (SELECT t.value FROM ref_tags rt
                             JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = c.ref_id
                              AND t.namespace = 'STATUS'
                            LIMIT 1),
                          'open'
                        ) NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out')
               )
         ORDER BY r.ref_id
         LIMIT %s
           FOR UPDATE OF r SKIP LOCKED
        """,
        (status_namespace, waiting_status, limit),
    ).fetchall()


def wake_children_deadline_exceeded(
    conn: Connection | Cursor, *, status_namespace: str, waiting_status: str, limit: int
) -> list[tuple[Any, ...]]:
    """Lock child waiters whose deadline has expired. Reads wake_when and wake_deadline;
    writes no meta keys.
    """
    return conn.execute(
        """
        SELECT r.ref_id, r.meta->'wake_when'->'payload'->'child_job_ids'
          FROM refs r
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s
                    AND t.value = %s
               )
           AND r.meta->'wake_when'->>'kind' = 'children_done'
           AND (r.meta->>'wake_deadline') IS NOT NULL
           AND (r.meta->>'wake_deadline')::double precision
               <= extract(epoch from now())
         ORDER BY r.ref_id
         LIMIT %s
           FOR UPDATE OF r SKIP LOCKED
        """,
        (status_namespace, waiting_status, limit),
    ).fetchall()


def wake_at_time(
    conn: Connection | Cursor,
    *,
    status_namespace: str,
    waiting_status: str,
    job_type: str,
    why_pattern: str,
    hold_seconds: int,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Lock timed waiters ready to wake or exceed the lane hold. Reads wake_when, job_type
    and lane_park_at; writes no meta keys.
    """
    return conn.execute(
        """
        SELECT r.ref_id
          FROM refs r
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s
                    AND t.value = %s
               )
           AND r.meta->'wake_when'->>'kind' = 'at_time'
           AND (
               (r.meta->'wake_when'->'payload'->>'ts')::bigint
                   <= extract(epoch from now())::bigint
               OR (
                   r.meta->>'job_type' = %s
                   AND r.meta->'wake_when'->'payload'->>'why' LIKE %s
                   AND (r.meta->'wake_when'->'payload'->>'ts')::bigint
                       >= (r.meta->>'lane_park_at')::bigint + %s
               )
           )
         ORDER BY r.ref_id
         LIMIT %s
           FOR UPDATE OF r SKIP LOCKED
        """,
        (status_namespace, waiting_status, job_type, why_pattern, hold_seconds, limit),
    ).fetchall()


def wake_tag_cleared(
    conn: Connection | Cursor, *, status_namespace: str, waiting_status: str, limit: int
) -> list[tuple[Any, ...]]:
    """Lock jobs waiting for a tag to be cleared. Reads wake_when; writes no meta keys."""
    return conn.execute(
        """
        SELECT r.ref_id, r.meta->'wake_when'->'payload'->>'tag'
          FROM refs r
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s
                    AND t.value = %s
               )
           AND r.meta->'wake_when'->>'kind' = 'tag_cleared'
         ORDER BY r.ref_id
         LIMIT %s
           FOR UPDATE OF r SKIP LOCKED
        """,
        (status_namespace, waiting_status, limit),
    ).fetchall()


def wake_tag_added(
    conn: Connection | Cursor, *, status_namespace: str, waiting_status: str, limit: int
) -> list[tuple[Any, ...]]:
    """Lock jobs waiting for a tag to be added. Reads wake_when; writes no meta keys."""
    return conn.execute(
        """
        SELECT r.ref_id, r.meta->'wake_when'->'payload'->>'tag'
          FROM refs r
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s
                    AND t.value = %s
               )
           AND r.meta->'wake_when'->>'kind' = 'tag_added'
         ORDER BY r.ref_id
         LIMIT %s
           FOR UPDATE OF r SKIP LOCKED
        """,
        (status_namespace, waiting_status, limit),
    ).fetchall()


def wake_cancel_override(
    conn: Connection | Cursor, *, status_namespace: str, cancel_status: str, limit: int
) -> list[tuple[Any, ...]]:
    """Lock cancelled parked jobs with no outstanding submit or compute. Reads wake_when,
    park_reason, compute_handle and submit_started_at; writes no meta keys.
    """
    return conn.execute(
        """
        SELECT r.ref_id
          FROM refs r
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s
                    AND t.value = %s
               )
           AND (r.meta ? 'wake_when' OR r.meta->>'park_reason' = 'memory')
           AND r.meta->>'compute_handle' IS NULL
           AND r.meta->>'submit_started_at' IS NULL
         ORDER BY r.ref_id
         LIMIT %s
           FOR UPDATE OF r SKIP LOCKED
        """,
        (status_namespace, cancel_status, limit),
    ).fetchall()


def stamp_completion(conn: Connection | Cursor, *, fields: Jsonb, job_id: int) -> None:
    """Merge the prepared terminal timing and footprint into a job. Reads existing meta;
    writes finished_at, wall_s, node and footprint.
    """
    conn.execute(
        "UPDATE refs SET meta = meta || %s::jsonb WHERE ref_id = %s",
        (fields, job_id),
    )
