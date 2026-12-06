"""Job-row live queue SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg import Connection, Cursor


def active_job_for_idem(
    conn: Connection | Cursor, *, idem_key: str, terminal_statuses: Sequence[str]
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta keys: idem_key."""
    return conn.execute(
        """
        SELECT r.ref_id
          FROM refs r
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'idem_key' = %s
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS'
                    AND t.value = ANY(%s)
               )
         ORDER BY r.ref_id DESC
         LIMIT 1
        """,
        (idem_key, terminal_statuses),
    ).fetchone()


def claimable_capped_types(
    conn: Connection | Cursor,
    *,
    executor: str,
    job_types: Sequence[str],
    status_namespace: str,
    claimable_statuses: Sequence[str],
) -> list[tuple[Any, ...]]:
    """Return distinct job_type. Reads meta keys: job_type, executor."""
    return conn.execute(
        "SELECT DISTINCT r.meta->>'job_type' FROM refs r "
        "WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "AND r.meta->>'executor' = %s "
        "AND r.meta->>'job_type' = ANY(%s) "
        "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
        "USING (tag_id) WHERE rt.ref_id = r.ref_id "
        "AND t.namespace = %s AND t.value = ANY(%s))",
        (executor, job_types, status_namespace, claimable_statuses),
    ).fetchall()


def running_by_type(
    conn: Connection | Cursor,
    *,
    executor: str,
    host: str,
    status_namespace: str,
    running_status: str,
) -> list[tuple[Any, ...]]:
    """Return job_type, params.pass, count. Reads meta keys: job_type, params, pass, executor, lease_host."""
    return conn.execute(
        "SELECT r2.meta->>'job_type', r2.meta->'params'->>'pass', "
        "count(*) FROM refs r2 "
        "WHERE r2.kind = 'job' AND r2.retired_at IS NULL "
        "AND r2.meta->>'executor' = %s "
        "AND r2.meta->>'lease_host' = %s "
        "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
        "USING (tag_id) WHERE rt.ref_id = r2.ref_id "
        "AND t.namespace = %s AND t.value = %s) "
        "GROUP BY 1, 2",
        (executor, host, status_namespace, running_status),
    ).fetchall()


def lane_waiter(
    conn: Connection | Cursor,
    *,
    class_default_priority: float,
    default_priority: float,
    job_id: int,
    status_namespace: str,
    claimable_statuses: Sequence[str],
    waiter_default_priority: float,
    aged_default_priority: float,
    aged_base_priority: float,
    executor: str,
    top_status_namespace: str,
    top_claimable_statuses: Sequence[str],
    top_default_priority: float,
    order_params: Sequence[Any],
    excluded_job_id: int,
    waiter_executor: str,
    host: str | None,
    waiter_status_namespace: str,
    waiter_claimable_statuses: Sequence[str],
    suspend_params: Sequence[Any],
    class_rank_case: str,
    top_class_rank_case: str,
    release_leg_rank: float,
    rank_sql: str,
    aged_sql: str,
    suspend_sql: str,
    waiter_key: str,
    my_key: str,
) -> tuple[Any, ...] | None:
    """Return one when a higher-ranked waiter exists. Reads meta keys: job_type, executor, params, target_node, lease_until."""
    return conn.execute(
        f"""
        WITH me AS (
          SELECT r.ref_id AS ref_id,
                 {class_rank_case} AS base_class,
                 COALESCE(r.prio, %s)::float8 AS prio,
                 r.meta->>'job_type' AS job_type
            FROM refs r WHERE r.ref_id = %s
        )
        SELECT 1
          FROM refs r
          CROSS JOIN me
          CROSS JOIN LATERAL (
                SELECT max(rt.created_at) AS qs
                  FROM ref_tags rt JOIN tags t USING (tag_id)
                 WHERE rt.ref_id = r.ref_id
                   AND t.namespace = %s AND t.value = ANY(%s)
              ) q
          CROSS JOIN LATERAL (
                SELECT COALESCE(EXTRACT(EPOCH FROM (now() - q.qs))::float8, 0)
                       AS age_s,
                       {class_rank_case} AS base_class
              ) b
          CROSS JOIN LATERAL (
                SELECT min({top_class_rank_case}) AS top_class,
                       bool_or({top_class_rank_case}
                               = {release_leg_rank}) AS has_release
                  FROM refs r3
                 WHERE r3.kind = 'job' AND r3.retired_at IS NULL
                   AND r3.meta->>'executor' = %s
                   AND EXISTS (
                         SELECT 1 FROM ref_tags rt3 JOIN tags t3 USING (tag_id)
                          WHERE rt3.ref_id = r3.ref_id
                            AND t3.namespace = %s AND t3.value = ANY(%s)
                       )
                   AND COALESCE(r3.prio, %s)::float8 <> 1
              ) t
          CROSS JOIN LATERAL (
                SELECT {rank_sql} AS crank, {aged_sql} AS aged
              ) o
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.ref_id <> %s
           AND r.meta->>'executor' = %s
           AND (
                (r.meta->'params'->>'target_node') IS NULL
             OR (r.meta->'params'->>'target_node') = %s
           )
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s AND t.value = ANY(%s)
               )
           AND (
                (r.meta->>'lease_until') IS NULL
             OR (r.meta->>'lease_until')::timestamptz < now()
           ){suspend_sql}
           AND {waiter_key} < {my_key}
         LIMIT 1
        """,
        (
            class_default_priority,
            default_priority,
            job_id,
            status_namespace,
            claimable_statuses,
            waiter_default_priority,
            aged_default_priority,
            aged_base_priority,
            executor,
            top_status_namespace,
            top_claimable_statuses,
            top_default_priority,
            *order_params,
            excluded_job_id,
            waiter_executor,
            host,
            waiter_status_namespace,
            waiter_claimable_statuses,
            *suspend_params,
        ),
    ).fetchone()


def parent_pause_gaps(
    conn: Connection | Cursor,
    *,
    executors: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    status_namespace: str,
    claimable_statuses: Sequence[str],
    doable_exclusion_sql: str,
    not_served_wait_sql: str,
    parent_gate_sql: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent OPEN tag value. Reads meta keys: executor."""
    return conn.execute(
        f"""
        SELECT r.ref_id, pt.value
          FROM refs r
          JOIN ref_tags prt ON prt.ref_id = r.parent_id
          JOIN tags pt ON pt.tag_id = prt.tag_id
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'executor' = ANY(%s)
           AND pt.namespace = 'OPEN'
           AND {doable_exclusion_sql}
           AND {not_served_wait_sql}
           AND {parent_gate_sql}
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = %s AND t.value = ANY(%s)
               )
        """,
        (executors, terminal_todo_statuses, status_namespace, claimable_statuses),
    ).fetchall()


def queued_build_parents(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return distinct parent_id. Reads meta keys: job_type."""
    return conn.execute(
        "SELECT DISTINCT parent_id FROM refs j"
        " WHERE j.kind = 'job' AND j.retired_at IS NULL"
        " AND j.parent_id IS NOT NULL"
        " AND j.meta->>'job_type' = 'run_slice'"
        " AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)"
        "  WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'"
        "  AND t.value = 'queued')"
    ).fetchall()


def uninstalled_job_types(
    conn: Connection | Cursor, *, installed_job_types: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return job_type, count. Reads meta keys: job_type."""
    return conn.execute(
        "SELECT r.meta->>'job_type', count(*) FROM refs r "
        " WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "   AND r.meta->>'job_type' IS NOT NULL "
        "   AND r.meta->>'job_type' <> ALL(%s) "
        "   AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "                WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
        "                  AND t.value IN ('queued', 'yielded')) "
        " GROUP BY 1 ORDER BY 1",
        (installed_job_types,),
    ).fetchall()


def starved_control_jobs(
    conn: Connection | Cursor,
    *,
    executor: str,
    claimable_statuses: Sequence[str],
    origins: Sequence[str],
    job_types: Sequence[str],
    default_priority: float,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta, queued_since. Reads meta keys: executor, origin, job_type."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta,
                   max(rt.created_at) AS queued_since
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'executor' = %s
               AND t.namespace = 'STATUS' AND t.value = ANY(%s)
               AND (
                    r.meta->>'origin' = ANY(%s)
                 OR r.meta->>'job_type' = ANY(%s)
                 OR (r.meta->>'origin' IS NULL
                     AND COALESCE(r.prio, %s)::float8 <= 2)
               )
             GROUP BY r.ref_id, r.meta
             ORDER BY queued_since ASC
             LIMIT %s
            """,
        (executor, claimable_statuses, origins, job_types, default_priority, limit),
    ).fetchall()


def unschedulable_candidates(
    conn: Connection | Cursor, *, claimable_statuses: Sequence[str], limit: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads meta keys: none."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = ANY(%s)
             ORDER BY r.ref_id
             LIMIT %s
            """,
        (claimable_statuses, limit),
    ).fetchall()


def expired_running_jobs(
    conn: Connection | Cursor,
    *,
    lease_owning_executors: Sequence[str],
    grace: str,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, status created_at, meta. Reads meta keys: executor, lease_until."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, rt.created_at, r.meta
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'running'
               AND COALESCE(r.meta->>'executor', '') <> ALL(%s)
               AND rt.created_at < now() - %s::interval
               AND (
                    (r.meta->>'lease_until') IS NULL
                 OR (r.meta->>'lease_until')::timestamptz < now()
               )
             ORDER BY r.ref_id
             LIMIT %s
            """,
        (lease_owning_executors, grace, limit),
    ).fetchall()


def dead_node_orphans(
    conn: Connection | Cursor,
    *,
    grace: str,
    processes: Sequence[str],
    silence: str,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, target_node, meta. Reads meta keys: params, target_node, executor, lease_until."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta->'params'->>'target_node' AS target_node, r.meta
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'running'
               AND r.meta->>'executor' = 'ssh_node'
               AND (r.meta->>'lease_until') IS NOT NULL
               AND (r.meta->>'lease_until')::timestamptz < now() - %(grace)s::interval
               AND (r.meta->'params'->>'target_node') IS NOT NULL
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
             ORDER BY r.ref_id
             LIMIT %(limit)s
            """,
        {"grace": grace, "procs": processes, "silence": silence, "limit": limit},
    ).fetchall()


def dead_node_queued(
    conn: Connection | Cursor,
    *,
    grace: str,
    processes: Sequence[str],
    silence: str,
    limit: int,
    claimable_statuses: Sequence[str],
) -> list[tuple[Any, ...]]:
    """Return ref_id, target_node, meta. Reads meta keys: params, target_node, lease_until, idem_key."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta->'params'->>'target_node' AS target_node, r.meta
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = ANY(%(claimable)s)
               AND (r.meta->>'lease_until') IS NULL
               AND (r.meta->'params'->>'target_node') IS NOT NULL
               AND COALESCE(r.meta->>'idem_key', '') NOT LIKE 'quest_tick:%%'
               AND r.created_at < now() - %(grace)s::interval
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
             ORDER BY r.ref_id
             LIMIT %(limit)s
            """,
        {
            "grace": grace,
            "procs": processes,
            "silence": silence,
            "limit": limit,
            "claimable": claimable_statuses,
        },
    ).fetchall()


def running_on_process(
    conn: Connection | Cursor, *, host: str, process: str | None
) -> tuple[Any, ...] | None:
    """Return one when an unexpired running lease exists. Reads meta keys: lease_host, lease_process, lease_until."""
    return conn.execute(
        """
        SELECT 1
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'job'
           AND r.retired_at IS NULL
           AND t.namespace = 'STATUS'
           AND t.value = 'running'
           AND r.meta->>'lease_host' = %s
           AND r.meta->>'lease_process' IS NOT DISTINCT FROM %s
           AND (r.meta->>'lease_until')::timestamptz > now()
         LIMIT 1
        """,
        (host, process),
    ).fetchone()


def running_occupancy(
    conn: Connection | Cursor, *, status_namespace: str, running_status: str
) -> list[tuple[Any, ...]]:
    """Return executor, job_type, count. Reads meta keys: executor, job_type."""
    return conn.execute(
        "SELECT r.meta->>'executor', r.meta->>'job_type', count(*) "
        "FROM refs r "
        "WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t "
        "USING (tag_id) WHERE rt.ref_id = r.ref_id "
        "AND t.namespace = %s AND t.value = %s) "
        "GROUP BY 1, 2 ORDER BY 1, 3 DESC, 2",
        (status_namespace, running_status),
    ).fetchall()


def running_leases(
    conn: Connection | Cursor, *, host: str | None
) -> list[tuple[Any, ...]]:
    """Return ref_id, job_type, executor, host, process, started, lease_until. Reads meta keys: job_type, executor, lease_host, lease_process, started_at, lease_until."""
    return conn.execute(
        """
                SELECT r.ref_id,
                       COALESCE(r.meta->>'job_type', '?')      AS job_type,
                       COALESCE(r.meta->>'executor', '?')      AS executor,
                       COALESCE(r.meta->>'lease_host', '?')    AS host,
                       COALESCE(r.meta->>'lease_process', '?') AS process,
                       precis_try_timestamptz(r.meta->>'started_at')    AS started,
                       precis_try_timestamptz(r.meta->>'lease_until')   AS lease_until
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.retired_at IS NULL
                   AND r.meta->>'lease_host' IS NOT NULL
                   AND EXISTS (
                       SELECT 1 FROM ref_tags rt
                       JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id
                         AND t.namespace = 'STATUS' AND t.value = 'running'
                   )
                   AND (%(host)s::text IS NULL OR r.meta->>'lease_host' = %(host)s)
                 ORDER BY 4, 1
                """,
        {"host": host},
    ).fetchall()


def queue_position(
    conn: Connection | Cursor,
    *,
    aging_params: Sequence[Any],
    bucket_params: Sequence[Any],
    status_namespace: str,
    claimable_statuses: Sequence[str],
    class_default_priority: float,
    rank_default_priority: float,
    aged_default_priority: float,
    executor: str,
    top_status_namespace: str,
    top_claimable_statuses: Sequence[str],
    top_default_priority: float,
    top_hold_params: Sequence[Any],
    queue_executor: str,
    queue_status_namespace: str,
    queue_claimable_statuses: Sequence[str],
    suspend_params: Sequence[Any],
    hold_params: Sequence[Any],
    job_id: int,
    meta_job_id: int,
    updated_job_id: int,
    status_job_id: int,
    target_status_namespace: str,
    rank_sql: str,
    asql: str,
    factory_pref_sql: str,
    bucket_sql: str,
    dispatch_score_sql: str,
    class_rank_case: str,
    top_class_rank_case: str,
    release_leg_rank: float,
    top_hold_sql: str,
    susp_sql: str,
    hold_sql: str,
    claim_order_prefix_sql: str,
) -> tuple[Any, ...] | None:
    """Return queue count, ahead count, queued_since, base class, claim rank, ahead counts by class, preferred ahead count, meta, updated_at, status. Reads meta keys: executor."""
    return conn.execute(
        f"""
                WITH q AS (
                  SELECT r.ref_id, q2.qs AS qs, {rank_sql} AS claim_rank,
                         {asql} AS aged_prio, b.base_class AS bclass,
                         {factory_pref_sql} AS factory_pref,
                         {bucket_sql} AS aged_past_class_age,
                         {dispatch_score_sql} AS dispatch_score
                    FROM refs r
                    CROSS JOIN LATERAL (
                          SELECT max(rt.created_at) AS qs
                            FROM ref_tags rt JOIN tags t USING (tag_id)
                           WHERE rt.ref_id = r.ref_id
                             AND t.namespace = %s AND t.value = ANY(%s)
                        ) q2
                    CROSS JOIN LATERAL (
                          SELECT COALESCE(EXTRACT(EPOCH FROM (now() - q2.qs))::float8, 0)
                                 AS age_s,
                                 {class_rank_case} AS base_class
                        ) b
                    CROSS JOIN LATERAL (
                          SELECT min({top_class_rank_case})
                                 AS top_class,
                                 bool_or({top_class_rank_case}
                                         = {release_leg_rank}) AS has_release
                            FROM refs r3
                           WHERE r3.kind = 'job' AND r3.retired_at IS NULL
                             AND r3.meta->>'executor' = %s
                             AND EXISTS (
                                   SELECT 1 FROM ref_tags rt3
                                     JOIN tags t3 USING (tag_id)
                                    WHERE rt3.ref_id = r3.ref_id
                                      AND t3.namespace = %s AND t3.value = ANY(%s)
                                 )
                             AND COALESCE(r3.prio, %s)::float8 <> 1
                             {top_hold_sql}
                        ) t
                   WHERE r.kind = 'job' AND r.retired_at IS NULL
                     AND r.meta->>'executor' = %s
                     AND EXISTS (SELECT 1 FROM ref_tags rt
                                   JOIN tags t USING (tag_id)
                                  WHERE rt.ref_id = r.ref_id
                                    AND t.namespace = %s AND t.value = ANY(%s))
                     {susp_sql}
                     {hold_sql}
                ), ranked AS (
                  SELECT q.*, row_number() OVER (
                      ORDER BY {claim_order_prefix_sql}, aged_prio, qs, ref_id
                  ) AS position
                    FROM q
                ), target AS (
                  SELECT * FROM ranked WHERE ref_id = %s
                ), ahead AS (
                  SELECT * FROM ranked WHERE position < (SELECT position FROM target)
                )
                SELECT (SELECT count(*) FROM ranked),
                       (SELECT count(*) FROM ahead),
                       (SELECT qs FROM target),
                       (SELECT bclass FROM target),
                       (SELECT claim_rank FROM target),
                       (SELECT jsonb_object_agg(bclass::text, c) FROM (
                            SELECT bclass, count(*) AS c FROM ahead GROUP BY bclass
                       ) s),
                       (SELECT count(*) FROM ahead WHERE factory_pref = 0),
                       (SELECT r2.meta FROM refs r2 WHERE r2.ref_id = %s),
                       (SELECT r2.updated_at FROM refs r2
                         WHERE r2.ref_id = %s),
                       (SELECT t2.value FROM ref_tags rt2
                          JOIN tags t2 ON t2.tag_id = rt2.tag_id
                         WHERE rt2.ref_id = %s AND t2.namespace = %s
                         ORDER BY rt2.created_at DESC LIMIT 1)
                """,
        (
            *aging_params,
            *bucket_params,
            status_namespace,
            claimable_statuses,
            class_default_priority,
            rank_default_priority,
            aged_default_priority,
            executor,
            top_status_namespace,
            top_claimable_statuses,
            top_default_priority,
            *top_hold_params,
            queue_executor,
            queue_status_namespace,
            queue_claimable_statuses,
            *suspend_params,
            *hold_params,
            job_id,
            meta_job_id,
            updated_job_id,
            status_job_id,
            target_status_namespace,
        ),
    ).fetchone()


def running_types_for_executor(
    conn: Connection | Cursor,
    *,
    executor: str,
    status_namespace: str,
    running_status: str,
) -> list[tuple[Any, ...]]:
    """Return job_type, count. Reads meta keys: job_type, executor."""
    return conn.execute(
        """
                SELECT COALESCE(r.meta->>'job_type', '?'), count(*)
                  FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'executor' = %s
                   AND t.namespace = %s AND t.value = %s
                 GROUP BY 1 ORDER BY 2 DESC, 1
                """,
        (executor, status_namespace, running_status),
    ).fetchall()


def simulation_queue(
    conn: Connection | Cursor,
    *,
    root_id: int,
    served_root_id: int,
    parent_gated_executors: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    statuses: Sequence[str],
    job_types: Sequence[str],
    limit: int,
    offset: int,
    parent_gate_sql: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, meta, status, stamped, paused, unschedulable_alert. Reads meta keys: executor, job_type."""
    return conn.execute(
        f"""
                WITH RECURSIVE scope(ref_id) AS (
                    (SELECT ref_id FROM refs WHERE ref_id = %s
                     UNION
                     SELECT s.ref_id FROM links l
                     JOIN refs s ON s.ref_id = l.src_ref_id
                     WHERE l.dst_ref_id = %s AND l.relation = 'serves'
                       AND s.kind = 'structure' AND s.retired_at IS NULL)
                    UNION
                    SELECT child.ref_id FROM refs child
                    JOIN scope p ON p.ref_id = child.parent_id
                )
                SELECT j.ref_id, j.title, j.meta, st.value, st.stamped,
                       j.meta->>'executor' = ANY(%s)
                           AND {parent_gate_sql} AS paused,
                       (
                           SELECT a.ref_id FROM refs a
                            WHERE a.kind = 'alert' AND a.retired_at IS NULL
                              AND a.resolved_at IS NULL
                              AND a.alert_source = 'scheduler'
                              AND a.fingerprint = 'unschedulable:' || j.ref_id
                            ORDER BY a.ref_id DESC LIMIT 1
                       ) AS unschedulable_alert
                  FROM scope JOIN refs j USING (ref_id)
                  JOIN LATERAL (
                      SELECT t.value, rt.created_at AS stamped
                        FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                         AND (rt.expires_at IS NULL OR rt.expires_at > now())
                       ORDER BY rt.created_at DESC, rt.tag_id DESC LIMIT 1
                  ) st ON st.value = ANY(%s)
                 WHERE j.kind = 'job' AND j.retired_at IS NULL
                   AND j.meta->>'job_type' = ANY(%s)
                 ORDER BY st.stamped, j.ref_id
                 LIMIT %s OFFSET %s
                """,
        (
            root_id,
            served_root_id,
            parent_gated_executors,
            terminal_todo_statuses,
            statuses,
            job_types,
            limit,
            offset,
        ),
    ).fetchall()


def dark_lanes(
    conn: Connection | Cursor,
    *,
    parent_gated_executors: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    claimable_statuses: Sequence[str],
    dark_minutes: float,
    parent_gate_sql: str,
) -> list[tuple[Any, ...]]:
    """Return executor, queued, oldest minutes, last claim minutes. Reads meta keys: executor, started_at."""
    return conn.execute(
        f"""
        WITH cand AS (
          SELECT r.meta->>'executor' AS executor,
                 rt.created_at,
                 (r.meta->>'executor' = ANY(%s)
                  AND {parent_gate_sql}) AS gated
            FROM refs r
            JOIN ref_tags rt ON rt.ref_id = r.ref_id
            JOIN tags t ON t.tag_id = rt.tag_id
           WHERE r.kind = 'job' AND r.retired_at IS NULL
             AND t.namespace = 'STATUS' AND t.value = ANY(%s)
             AND r.meta->>'executor' IS NOT NULL
        ),
        q AS (
          SELECT executor,
                 count(*) FILTER (WHERE NOT gated)::int AS queued,
                 min(created_at) FILTER (WHERE NOT gated) AS oldest
            FROM cand
           GROUP BY 1
          HAVING min(created_at) FILTER (WHERE NOT gated)
                 < now() - %s::float8 * interval '1 minute'
        )
        SELECT q.executor, q.queued,
               extract(epoch FROM now() - q.oldest) / 60.0,
               extract(epoch FROM now() - s.last_claim) / 60.0
          FROM q
          LEFT JOIN LATERAL (
            SELECT max((r2.meta->>'started_at')::timestamptz) AS last_claim
              FROM refs r2
             WHERE r2.kind = 'job' AND r2.retired_at IS NULL
               AND r2.meta->>'executor' = q.executor
          ) s ON true
         WHERE NOT EXISTS (
               SELECT 1 FROM refs r3
                 JOIN ref_tags rt3 ON rt3.ref_id = r3.ref_id
                 JOIN tags t3 ON t3.tag_id = rt3.tag_id
                WHERE r3.kind = 'job' AND r3.retired_at IS NULL
                  AND t3.namespace = 'STATUS' AND t3.value = 'running'
                  AND r3.meta->>'executor' = q.executor)
        """,
        (
            parent_gated_executors,
            terminal_todo_statuses,
            claimable_statuses,
            dark_minutes,
        ),
    ).fetchall()


def polling_jobs(
    conn: Connection | Cursor, *, executor: str, host: str | None, running_status: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, meta. Reads meta keys: executor, params, target_node."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, r.meta
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'executor' = %s
               AND r.meta ? 'compute_handle'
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


def cancelling_jobs(
    conn: Connection | Cursor, *, executor: str, host: str | None, cancel_status: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, meta. Reads meta keys: executor, params, target_node."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, r.meta
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'executor' = %s
               AND (r.meta ? 'compute_handle' OR r.meta ? 'submit_started_at')
               AND (r.meta->'params'->>'target_node') IS NOT DISTINCT FROM %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value = %s
                   )
             ORDER BY r.ref_id
            """,
        (executor, host, cancel_status),
    ).fetchall()


def gpu_reservations(
    conn: Connection | Cursor, *, resource: str, host: str, matching_resource: str
) -> list[tuple[Any, ...]]:
    """Return reserved.gpu_card, reserved slots in MB. Reads meta keys: reserved, gpu_card, slots, host."""
    return conn.execute(
        "SELECT meta->'reserved'->>'gpu_card', "
        "COALESCE((meta->'reserved'->'slots'->>%s)::bigint, 0) "
        "FROM refs WHERE kind = 'job' "
        "AND meta->'reserved'->>'host' = %s "
        "AND (meta->'reserved'->'slots' ? 'gpu' "
        "     OR meta->'reserved'->'slots' ? %s)",
        (resource, host, matching_resource),
    ).fetchall()


def pending_reservation_mb(
    conn: Connection | Cursor, *, resource: str, host: str, matching_resource: str
) -> tuple[Any, ...] | None:
    """Return sum of reserved slots in MB. Reads meta keys: reserved, slots, host."""
    return conn.execute(
        "SELECT COALESCE(SUM((meta->'reserved'->'slots'->>%s)::bigint), 0) "
        "FROM refs WHERE kind = 'job' "
        "AND meta->'reserved'->>'host' = %s "
        "AND meta->'reserved'->'slots' ? %s",
        (resource, host, matching_resource),
    ).fetchone()


def live_admissions(
    conn: Connection | Cursor, *, hosts: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return ref_id, handle, container, params, lease_host. Reads meta keys: compute_handle, container, params, lease_host, target_node, compute_handle_released."""
    return conn.execute(
        "SELECT r.ref_id, "
        "       r.meta->'compute_handle' AS handle, "
        "       r.meta->>'container' AS container, "
        "       r.meta->'params' AS params, "
        "       r.meta->>'lease_host' AS lease_host "
        "  FROM refs r "
        "  JOIN ref_tags rt ON rt.ref_id = r.ref_id "
        "  JOIN tags t ON t.tag_id = rt.tag_id "
        " WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "   AND t.namespace = 'STATUS' AND t.value = 'running' "
        "   AND (r.meta->>'lease_host' LIKE ANY(%(hosts)s) "
        "        OR r.meta->'params'->>'target_node' LIKE ANY(%(hosts)s)) "
        "   AND r.meta->>'compute_handle_released' IS DISTINCT FROM 'true'",
        {"hosts": hosts},
    ).fetchall()


def running_slices_on_host(
    conn: Connection | Cursor, *, job_type: str, host: str, host_prefix: str
) -> tuple[Any, ...] | None:
    """Return count. Reads meta keys: job_type, lease_host."""
    return conn.execute(
        """
                SELECT count(*) FROM refs r
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = %s
                   AND (r.meta->>'lease_host' = %s
                        OR starts_with(r.meta->>'lease_host', %s))
                   AND EXISTS (
                         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                          WHERE rt.ref_id = r.ref_id
                            AND t.namespace = 'STATUS'
                            AND t.value = 'running'
                       )
                """,
        (job_type, host, host_prefix),
    ).fetchone()


def nonterminal_children(
    conn: Connection | Cursor, *, job_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id. Reads meta keys: none."""
    return conn.execute(
        """
        SELECT c.ref_id
          FROM refs c
         WHERE c.ref_id = ANY(%s)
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
         ORDER BY c.ref_id
        """,
        (job_ids,),
    ).fetchall()


_ORPHANED_DETACHED_SQL = """
SELECT r.ref_id, r.title, r.meta
  FROM refs r
 WHERE r.kind = 'job'
   AND r.retired_at IS NULL
   AND r.meta->>'executor' = %s
   AND r.meta->'compute_handle' ? 'boot_id'
   AND r.meta->>'compute_handle_released' IS DISTINCT FROM 'true'
   AND NOT (r.meta ? 'detached_orphan_reaped')
   AND NOT (r.meta ? 'detached_orphan_skipped')
   AND (r.meta->'params'->>'target_node') = %s
   AND EXISTS (
         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
          WHERE rt.ref_id = r.ref_id
            AND t.namespace = 'STATUS'
            AND t.value = ANY(%s)
            AND rt.created_at < now() - make_interval(secs => %s)
       )
 ORDER BY r.ref_id
 LIMIT %s
"""


def orphaned_detached_jobs(
    conn: Connection | Cursor,
    *,
    executor: str,
    host: str | None,
    terminal_statuses: Sequence[str],
    grace_seconds: float,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, meta. Reads meta keys: executor, compute_handle.boot_id, compute_handle_released, detached_orphan_reaped, detached_orphan_skipped, params.target_node."""
    return conn.execute(
        _ORPHANED_DETACHED_SQL,
        (executor, host, terminal_statuses, grace_seconds, limit),
    ).fetchall()


def reclaim_settled_job_holds(
    conn: Connection | Cursor,
    *,
    terminal_statuses: Sequence[str],
    grace_seconds: float,
    child_holder_pattern: str,
    holder_job_id_sql: str,
) -> tuple[Any, ...] | None:
    """Return deleted hold count, refunded slot count. Reads meta keys: none."""
    _JOB_CHILD_HOLDER_RE = child_holder_pattern
    _HOLD_JOB_ID = holder_job_id_sql
    return conn.execute(
        "WITH doomed AS ("
        "  DELETE FROM resource_slot_holds h "
        "  WHERE h.holder LIKE 'job:%%' "
        "    AND h.holder !~ '" + _JOB_CHILD_HOLDER_RE + "' "
        "    AND NOT EXISTS ("
        "      SELECT 1 FROM refs r "
        f"      WHERE r.ref_id = {_HOLD_JOB_ID} "
        "        AND r.kind = 'job' AND r.retired_at IS NULL "
        "        AND NOT EXISTS ("
        "          SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
        "          WHERE rt.ref_id = r.ref_id "
        "            AND t.namespace = 'STATUS' AND t.value = ANY(%s)"
        "            AND rt.created_at < now() - make_interval(secs => %s)"
        "        )"
        "    ) "
        "  RETURNING h.host, h.resource, h.units"
        "), grouped AS ("
        "  SELECT host, resource, SUM(units) AS units_sum FROM doomed "
        "  GROUP BY host, resource"
        "), refunded AS ("
        "  UPDATE resource_slots s SET free = LEAST(s.capacity, s.free + g.units_sum) "
        "  FROM grouped g "
        "  WHERE s.host = g.host AND s.resource = g.resource "
        "  RETURNING s.host"
        ") "
        "SELECT (SELECT COUNT(*) FROM doomed), (SELECT COUNT(*) FROM refunded)",
        (terminal_statuses, grace_seconds),
    ).fetchone()


_PINNED_CANDIDATE_SQL = """
      FROM refs r
      JOIN ref_tags rt ON rt.ref_id = r.ref_id
      JOIN tags t ON t.tag_id = rt.tag_id
     WHERE r.kind = 'job'
       AND r.retired_at IS NULL
       AND t.namespace = 'STATUS'
       AND (r.meta->'params'->>'target_node') IS NOT NULL
       AND (r.meta->>'executor') IS NOT NULL
       AND COALESCE(r.meta->>'idem_key', '') NOT LIKE 'quest_tick:%%'
       AND (
            (t.value = ANY(%(claimable)s)
             AND r.created_at < now() - make_interval(secs => %(qgrace)s))
         OR (t.value = 'running'
             AND r.meta->>'executor' = ANY(%(lease_owning)s)
             AND (r.meta->>'lease_until') IS NOT NULL
             AND (r.meta->>'lease_until')::timestamptz
                   < now() - make_interval(secs => %(rgrace)s))
       )
"""


def pinned_candidate_lanes(
    conn: Connection | Cursor,
    *,
    queued_grace_seconds: float,
    running_grace_seconds: float,
    claimable_statuses: Sequence[str],
    lease_owning_executors: Sequence[str],
) -> list[tuple[Any, ...]]:
    """Return target_node, executor. Reads meta keys: params.target_node, executor, idem_key, lease_until."""
    return conn.execute(
        "SELECT DISTINCT r.meta->'params'->>'target_node', r.meta->>'executor'"
        + _PINNED_CANDIDATE_SQL,
        {
            "qgrace": queued_grace_seconds,
            "rgrace": running_grace_seconds,
            "claimable": claimable_statuses,
            "lease_owning": lease_owning_executors,
        },
    ).fetchall()


def pinned_candidates_on_lanes(
    conn: Connection | Cursor,
    *,
    queued_grace_seconds: float,
    running_grace_seconds: float,
    claimable_statuses: Sequence[str],
    lease_owning_executors: Sequence[str],
    hosts: Sequence[str],
    executors: Sequence[str],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, status, target_node, executor, meta. Reads meta keys: params.target_node, executor, idem_key, lease_until."""
    return conn.execute(
        "SELECT r.ref_id, t.value, r.meta->'params'->>'target_node', "
        "r.meta->>'executor', r.meta"
        + _PINNED_CANDIDATE_SQL
        + """ AND (r.meta->'params'->>'target_node', r.meta->>'executor')
                      IN (SELECT * FROM unnest(%(nodes)s::text[], %(execs)s::text[]))
                 ORDER BY r.ref_id
                 LIMIT %(limit)s""",
        {
            **{
                "qgrace": queued_grace_seconds,
                "rgrace": running_grace_seconds,
                "claimable": claimable_statuses,
                "lease_owning": lease_owning_executors,
            },
            "nodes": hosts,
            "execs": executors,
            "limit": limit,
        },
    ).fetchall()


def parked_lanes(
    conn: Connection | Cursor,
    *,
    executor: str,
    claimable_statuses: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    gate: str,
) -> list[tuple[Any, ...]]:
    """Return lane. Reads meta keys: lane, params.lane, executor."""
    binds: list[Any] = []
    for _ in range(2):
        binds += [list(claimable_statuses), executor]
        if gate:
            binds.append(terminal_todo_statuses)
    return conn.execute(
        f"""
            SELECT lane FROM (
              SELECT r.meta->>'lane' AS lane
                FROM refs r
                JOIN ref_tags rt ON rt.ref_id = r.ref_id
                JOIN tags t ON t.tag_id = rt.tag_id
               WHERE r.kind = 'job' AND r.retired_at IS NULL
                 AND t.namespace = 'STATUS' AND t.value = ANY(%s)
                 AND r.meta->>'executor' = %s
                 {gate}
              UNION
              SELECT r.meta->'params'->>'lane'
                FROM refs r
                JOIN ref_tags rt ON rt.ref_id = r.ref_id
                JOIN tags t ON t.tag_id = rt.tag_id
               WHERE r.kind = 'job' AND r.retired_at IS NULL
                 AND t.namespace = 'STATUS' AND t.value = ANY(%s)
                 AND r.meta->>'executor' = %s
                 {gate}
            ) q
            WHERE lane IS NOT NULL
            """,
        tuple(binds),
    ).fetchall()


def attached_jobs(
    conn: Connection | Cursor,
    *,
    member_ids: Sequence[int],
    status_filter: str | None,
    window_bounds: Sequence[tuple[datetime | None, str]],
    job_type: str | None,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_id, link_member_id, title, job_type, status, created. Reads meta keys: job_type."""
    clauses = [
        "j.kind = 'job'",
        "j.retired_at IS NULL",
        "(j.parent_id = ANY(%s) OR lm.member_id IS NOT NULL)",
    ]
    params: list[Any] = [member_ids, member_ids, member_ids]
    if status_filter is not None:
        clauses.append("st.value = %s")
        params.append(status_filter)
    for bound, op in window_bounds:
        clauses.append(f"j.created_at {op} %s")
        params.append(bound)
    if job_type is not None:
        clauses.append("j.meta->>'job_type' = %s")
        params.append(job_type)
    params.append(limit)
    return conn.execute(
        f"""
            SELECT j.ref_id, j.parent_id, lm.member_id, j.title,
                   j.meta->>'job_type' AS job_type, st.value AS status,
                   to_char(j.created_at, 'YYYY-MM-DD"T"HH24:MI:SS') AS created
              FROM refs j
              LEFT JOIN (
                  SELECT rt.ref_id, t.value
                    FROM ref_tags rt
                    JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE t.namespace = 'STATUS'
                     AND (rt.expires_at IS NULL OR rt.expires_at > now())
              ) st ON st.ref_id = j.ref_id
              LEFT JOIN (
                  SELECT l.src_ref_id AS job_id, l.dst_ref_id AS member_id
                    FROM links l
                   WHERE l.dst_ref_id = ANY(%s)
                  UNION ALL
                  SELECT l.dst_ref_id AS job_id, l.src_ref_id AS member_id
                    FROM links l
                   WHERE l.src_ref_id = ANY(%s)
              ) lm ON lm.job_id = j.ref_id
             WHERE {" AND ".join(clauses)}
             ORDER BY j.ref_id DESC
             LIMIT %s
        """,
        params,
    ).fetchall()


def coordinator_parent_origin(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return executor and origin from meta for the coordinator parent."""
    return conn.execute(
        "SELECT meta->>'executor', meta->>'origin' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def lock_retirement_job(conn: Connection | Cursor, *, job_id: int) -> None:
    """Lock the retirement target by ref_id; returns nothing. Reads no meta keys."""
    conn.execute(
        "SELECT ref_id FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    )


def job_has_run_record(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return whether meta contains run_record, protecting archived run records."""
    return conn.execute(
        "SELECT meta ? 'run_record' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def lock_retarget_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return locked meta for retargeting; caller reads params, executor, job_type and
    requires. Returns the whole meta object.
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    ).fetchone()


def retarget_queued_tag(
    conn: Connection | Cursor, *, job_id: int, status_namespace: str, queued_status: str
) -> tuple[Any, ...] | None:
    """Return one when the queued status tag exists. Reads no meta keys; also reads
    ref_tags and tags.
    """
    return conn.execute(
        "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = %s AND t.namespace = %s AND t.value = %s",
        (
            job_id,
            status_namespace,
            queued_status,
        ),
    ).fetchone()


def lock_extension_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return locked meta for extending the job; caller reads
    params.resources.wall_seconds, deadline and compute_handle. Returns the whole
    meta object.
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    ).fetchone()


def extension_terminal_tag(
    conn: Connection | Cursor,
    *,
    job_id: int,
    status_namespace: str,
    terminal_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Return one for an unexpired terminal status tag. Reads no meta keys; also reads
    ref_tags and tags.
    """
    return conn.execute(
        "SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = %s AND t.namespace = %s "
        "AND t.value = ANY(%s) "
        "AND (rt.expires_at IS NULL OR rt.expires_at > now()) "
        "LIMIT 1",
        (
            job_id,
            status_namespace,
            terminal_statuses,
        ),
    ).fetchone()


def live_job_snapshot(
    conn: Connection | Cursor, *, status_namespace: str, job_id: int, columns_sql: str
) -> tuple[Any, ...] | None:
    """Return the supplied ref columns plus status value and stamped_at.
    The caller's columns are id, slug, kind, title, provider, meta, created_at,
    updated_at, retired_at, set_by, authors, year, human_verified_at,
    human_verified_by, human_verified_note, retraction_status, retracted_at,
    retraction_reason, retraction_url, retraction_checked_at, pdf_sha256,
    pdf_pages, pdf_role, auto_refresh_days, refreshed_at, parent_id, prio,
    alert_source, fingerprint, resolved_at, doi_status, doi_validated_at and
    owner_login. Returns whole meta without selecting individual keys; also
    reads ref_tags, tags and ref_identifiers through the supplied columns.
    """
    return conn.execute(
        f"SELECT {columns_sql}, st.value, st.stamped_at "
        "FROM refs r LEFT JOIN LATERAL ("
        "  SELECT t.value, rt.created_at AS stamped_at "
        "    FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "   WHERE rt.ref_id = r.ref_id AND t.namespace = %s "
        "   ORDER BY rt.created_at DESC LIMIT 1"
        ") st ON true "
        "WHERE r.ref_id = %s AND r.retired_at IS NULL",
        (
            status_namespace,
            job_id,
        ),
    ).fetchone()


def queued_job_age(
    conn: Connection | Cursor, *, job_id: int, claimable_statuses: Sequence[str]
) -> tuple[Any, ...] | None:
    """Return elapsed seconds since the job's claimable status was stamped. Reads no meta
    keys; also reads ref_tags and tags.
    """
    return conn.execute(
        "SELECT extract(epoch from now() - rt.created_at) "
        "FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'STATUS' "
        "AND t.value = ANY(%s)",
        (
            job_id,
            claimable_statuses,
        ),
    ).fetchone()


def wake_open_tag_prefix(
    conn: Connection | Cursor, *, job_id: int, tag_pattern: str
) -> tuple[Any, ...] | None:
    """Return one when a parked job has an OPEN tag matching the prefix pattern. Reads no
    meta keys; also reads ref_tags and tags.
    """
    return conn.execute(
        """
            SELECT 1
              FROM ref_tags rt
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = %s
               AND t.namespace = 'OPEN'
               AND t.value LIKE %s
             LIMIT 1
            """,
        (
            job_id,
            tag_pattern,
        ),
    ).fetchone()


def wake_open_tag(
    conn: Connection | Cursor, *, job_id: int, tag_value: str
) -> tuple[Any, ...] | None:
    """Return one when a parked job has the exact OPEN tag. Reads no meta keys; also reads
    ref_tags and tags.
    """
    return conn.execute(
        """
            SELECT 1
              FROM ref_tags rt
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = %s
               AND t.namespace = 'OPEN'
               AND t.value = %s
             LIMIT 1
            """,
        (
            job_id,
            tag_value,
        ),
    ).fetchone()


def lock_wake_job(conn: Connection | Cursor, *, job_id: int) -> None:
    """Lock the parked job before rechecking its status; returns nothing. Reads no meta
    keys.
    """
    conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s FOR UPDATE",
        (job_id,),
    )
