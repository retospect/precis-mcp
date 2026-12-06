"""Job-row live planning SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor


def stale_computing_pathways(
    conn: Connection | Cursor,
    *,
    max_age: str,
    terminal_statuses: Sequence[str],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return pathway ref_id; locks pathways. Reads job meta params.pathway_ref_id
    and pathway meta status. Also reads pathway refs, ref_tags and tags.
    """
    return conn.execute(
        """
                SELECT p.ref_id FROM refs p
                 WHERE p.kind = 'pathway' AND p.retired_at IS NULL
                   AND p.meta->>'status' = 'computing'
                   AND p.updated_at < now() - %(max_age)s::interval
                   AND NOT EXISTS (
                         SELECT 1 FROM refs j
                          WHERE j.kind = 'job' AND j.retired_at IS NULL
                            AND j.meta->'params'->>'pathway_ref_id' = p.ref_id::text
                            AND EXISTS (
                                  SELECT 1 FROM ref_tags rt JOIN tags t
                                      ON t.tag_id = rt.tag_id
                                   WHERE rt.ref_id = j.ref_id
                                     AND t.namespace = 'STATUS'
                                     AND t.value != ALL(%(terminal)s)
                                )
                       )
                 ORDER BY p.ref_id
                 LIMIT %(limit)s
                   FOR UPDATE OF p SKIP LOCKED
                """,
        {"max_age": max_age, "terminal": terminal_statuses, "limit": limit},
    ).fetchall()


def attention_unminted(
    conn: Connection | Cursor,
    *,
    threshold_minutes: int,
    terminal_job_statuses: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    todo_visibility_sql: str,
    job_visibility_sql: str,
    child_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Return todo ref_id, title, age_min. Reads todo meta executor and schedule;
    no job meta keys. Also reads todo refs, ref_tags and tags.
    """
    return conn.execute(
        f"""
            SELECT r.ref_id, r.title,
                   (EXTRACT(EPOCH FROM (now() - r.created_at)) / 60)::int
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {todo_visibility_sql}
               AND COALESCE(r.meta->>'executor', '') <> ''
               -- A recurring todo has no live job between cron ticks by design.
               AND NOT (COALESCE(r.meta, '{{}}'::jsonb) ? 'schedule')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) = 'open'
               AND r.created_at < now() - make_interval(mins => %s)
               AND NOT EXISTS (
                     SELECT 1 FROM refs c
                      WHERE c.parent_id = r.ref_id AND c.kind = 'job'
                        AND c.retired_at IS NULL
                        AND {job_visibility_sql}
                        AND COALESCE(
                              (SELECT t3.value FROM ref_tags rt3
                                 JOIN tags t3 ON t3.tag_id = rt3.tag_id
                                WHERE rt3.ref_id = c.ref_id AND t3.namespace = 'STATUS' LIMIT 1),
                              'queued'
                            ) <> ALL(%s)
                   )
               -- A parent waiting on live child todos is not a stalled mint:
               -- dispatch withholds its job until they resolve (the
               -- autocatpath aggregate waits on its seed todos this way).
               AND NOT EXISTS (
                     SELECT 1 FROM refs ct
                      WHERE ct.parent_id = r.ref_id AND ct.kind = 'todo'
                        AND ct.retired_at IS NULL
                        AND {child_visibility_sql}
                        AND COALESCE(
                              (SELECT t4.value FROM ref_tags rt4
                                 JOIN tags t4 ON t4.tag_id = rt4.tag_id
                                WHERE rt4.ref_id = ct.ref_id
                                  AND t4.namespace = 'STATUS' LIMIT 1),
                              'open'
                            ) <> ALL(%s)
                   )
             ORDER BY r.created_at
             LIMIT 50
            """,
        (threshold_minutes, terminal_job_statuses, terminal_todo_statuses),
    ).fetchall()


def quest_board_jobs(
    conn: Connection | Cursor,
    *,
    live_statuses: Sequence[str],
    parent_visibility_sql: str,
    job_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, visible parent_id, title, status, meta. Reads meta keys: none. Also reads ref_tags, refs, tags."""
    return conn.execute(
        f"""
            SELECT r.ref_id,
                   CASE WHEN {parent_visibility_sql}
                        THEN r.parent_id END,
                   r.title, t.value, r.meta
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND {job_visibility_sql}
               AND t.namespace = 'STATUS'
               AND t.value = ANY(%s)
             ORDER BY r.ref_id
            """,
        (live_statuses,),
    ).fetchall()


def pending_job_of_type(
    conn: Connection | Cursor, *, job_type: str
) -> tuple[Any, ...] | None:
    """Return one when a pending job exists. Reads meta keys: job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
        SELECT 1 FROM refs r
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'job_type' = %s
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open'
               ) NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out')
         LIMIT 1
        """,
        (job_type,),
    ).fetchone()


def dispatch_candidate_parents(
    conn: Connection | Cursor,
    *,
    open_statuses: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    limit: int,
    job_blocks_sql: str,
    parked_child_blocks_sql: str,
    doable_exclusion_sql: str,
) -> list[tuple[Any, ...]]:
    """Return todo ref_id. Reads todo meta executor, llm_tier and schedule,
    alert meta breaker_state and probe_parent, and supplied policy fragments.
    Also reads todo and alert refs, ref_tags and tags.
    """
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND (
                   r.meta ? 'executor'
                   OR r.meta ? 'llm_tier'
                   OR EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id
                          AND t.namespace = 'OPEN' AND t.value LIKE 'executor:%%'
                   )
               )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) = ANY(%s)
               AND NOT EXISTS (
                   SELECT 1 FROM refs c
                    WHERE c.parent_id = r.ref_id
                      AND c.kind = 'job'
                      AND c.retired_at IS NULL
                      AND """
        + job_blocks_sql
        + """
               )
               AND NOT EXISTS (
                   SELECT 1 FROM refs c
                    WHERE c.parent_id = r.ref_id
                      AND c.kind = 'todo'
                      AND c.retired_at IS NULL
                      AND COALESCE(
                            (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                              WHERE rt.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                            'open'
                          -- terminal statuses: TERMINAL_TODO_STATUSES — a
                          -- child parked on auto-timeout is settled, not live
                          -- (gr236586 planner wedge)
                          ) <> ALL(%s)
                      AND """
        + parked_child_blocks_sql
        + """
               )
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'OPEN'
                      AND """
        + doable_exclusion_sql
        + """
               )
               AND NOT (r.meta ? 'schedule')
               AND (
                   COALESCE(r.meta->>'executor',
                       CASE WHEN r.meta ? 'llm_tier' THEN 'claude_inproc' ELSE '' END
                   ) <> 'claude_inproc'
                   OR NOT EXISTS (
                       SELECT 1 FROM refs b WHERE b.kind = 'alert'
                        AND b.retired_at IS NULL AND b.resolved_at IS NULL
                        AND b.alert_source = 'breaker:infra-outage'
                        AND b.fingerprint = 'infra'
                        AND NOT COALESCE((b.meta->>'breaker_state' = 'half-open'
                            AND b.meta->>'probe_parent' = r.ref_id::text), false)
                   )
               )
             ORDER BY r.ref_id
             LIMIT %s
            """,
        (open_statuses, terminal_todo_statuses, limit),
    ).fetchall()


def lock_dispatch_parent(
    conn: Connection | Cursor,
    *,
    parent_id: int,
    open_statuses: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    job_blocks_sql: str,
    parked_child_blocks_sql: str,
    doable_exclusion_sql: str,
) -> tuple[Any, ...] | None:
    """Return todo ref_id, executor, job_type, params, has_auto_check, llm_tier,
    llm_select, executor_tag, parent_prio; locks the todo. Reads todo meta
    executor, job_type, params, auto_check, llm_tier, llm_select and supplied
    policy fragments. Also reads todo refs, ref_tags and tags.
    """
    return conn.execute(
        """
            SELECT r.ref_id,
                   r.meta->>'executor' AS executor,
                   r.meta->>'job_type' AS job_type,
                   r.meta->'params' AS params,
                   r.meta ? 'auto_check' AS has_auto_check,
                   r.meta->>'llm_tier' AS llm_tier,
                   r.meta->'llm_select' AS llm_select,
                   (SELECT t.value FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND t.namespace = 'OPEN'
                       AND t.value LIKE 'executor:%%'
                     LIMIT 1) AS executor_tag,
                   r.prio AS parent_prio
              FROM refs r
             WHERE r.ref_id = %s
               AND r.kind = 'todo'
               AND r.retired_at IS NULL
               AND (
                   r.meta ? 'executor'
                   OR r.meta ? 'llm_tier'
                   OR EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id
                          AND t.namespace = 'OPEN' AND t.value LIKE 'executor:%%'
                   )
               )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) = ANY(%s)
               AND NOT EXISTS (
                   SELECT 1 FROM refs c
                    WHERE c.parent_id = r.ref_id
                      AND c.kind = 'job'
                      AND c.retired_at IS NULL
                      AND """
        + job_blocks_sql
        + """
               )
               AND NOT EXISTS (
                   SELECT 1 FROM refs c
                    WHERE c.parent_id = r.ref_id
                      AND c.kind = 'todo'
                      AND c.retired_at IS NULL
                      AND COALESCE(
                            (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                              WHERE rt.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                            'open'
                          -- terminal statuses: TERMINAL_TODO_STATUSES — a
                          -- child parked on auto-timeout is settled, not live
                          -- (gr236586 planner wedge)
                          ) <> ALL(%s)
                      AND """
        + parked_child_blocks_sql
        + """
               )
               AND NOT EXISTS (
                   -- Re-check the exclusion registry inside the
                   -- FOR UPDATE — guards against a halt / ask-user
                   -- tag landing between candidate enumeration and
                   -- the lock.
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'OPEN'
                      AND """
        + doable_exclusion_sql
        + """
               )
             FOR UPDATE OF r SKIP LOCKED
            """,
        (parent_id, open_statuses, terminal_todo_statuses),
    ).fetchone()


def simulation_wait_ids(
    conn: Connection | Cursor,
    *,
    quest_id: int,
    terminal_todo_statuses: Sequence[str],
    job_types: Sequence[str],
    parent_gate_sql: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_gated. Reads meta keys: job_type. Also reads links, ref_tags, refs, tags."""
    return conn.execute(
        f"""
            WITH RECURSIVE roots AS (
                SELECT l.src_ref_id AS ref_id
                  FROM links l
                 WHERE l.dst_ref_id = %s AND l.relation = 'serves'
            ),
            subtree AS (
                SELECT ref_id FROM roots
                UNION
                SELECT r.ref_id
                  FROM refs r
                  JOIN subtree s ON r.parent_id = s.ref_id
                 WHERE r.retired_at IS NULL
            )
            SELECT j.ref_id,
                   {parent_gate_sql} AS parent_gated
              FROM refs j
              JOIN subtree s ON s.ref_id = j.ref_id
             WHERE j.kind = 'job'
               AND j.retired_at IS NULL
               AND (j.meta->>'job_type') = ANY(%s)
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'queued'
                   ) NOT IN ('succeeded', 'failed', 'cancelled')
            """,
        (quest_id, terminal_todo_statuses, job_types),
    ).fetchall()


def queued_simulation_count(
    conn: Connection | Cursor,
    *,
    job_types: Sequence[str],
    terminal_todo_statuses: Sequence[str],
    parent_gate_sql: str,
) -> tuple[Any, ...] | None:
    """Return count. Reads meta keys: job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        f"""
            SELECT count(*)
              FROM refs j
             WHERE j.kind = 'job'
               AND j.retired_at IS NULL
               AND (j.meta->>'job_type') = ANY(%s)
               AND NOT {parent_gate_sql}
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'queued'
                   ) NOT IN ('succeeded', 'failed', 'cancelled')
            """,
        (job_types, terminal_todo_statuses),
    ).fetchone()


def dispatch_stalls(
    conn: Connection | Cursor, *, stall_minutes: int, debounce_seconds: int
) -> tuple[Any, ...] | None:
    """Return n_stalled, oldest, n_running, n_parked, recent_life. Reads meta keys: executor, lease_until, pause_parks, wake_when, payload, ts. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
            WITH inproc AS (
                SELECT j.created_at, j.meta,
                       (SELECT t.value
                          FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1) AS status,
                       (SELECT rt.created_at
                          FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1) AS status_at
                  FROM refs j
                 WHERE j.kind = 'job'
                   AND j.retired_at IS NULL
                   AND j.meta->>'executor' = 'claude_inproc'
            )
            SELECT
                count(*) FILTER (
                    WHERE status = 'queued'
                      AND created_at < now() - (%(mins)s || ' minutes')::interval
                )::int AS n_stalled,
                min(created_at) FILTER (
                    WHERE status = 'queued'
                      AND created_at < now() - (%(mins)s || ' minutes')::interval
                ) AS oldest,
                count(*) FILTER (
                    WHERE status = 'running'
                      AND (meta->>'lease_until') IS NOT NULL
                      AND (meta->>'lease_until')::timestamptz > now()
                )::int AS n_running,
                count(*) FILTER (
                    WHERE status = 'waiting_time'
                      AND COALESCE((meta->>'pause_parks')::int, 0) > 0
                      AND (meta->'wake_when'->'payload'->>'ts')::double precision
                          > extract(epoch FROM now())
                )::int AS n_parked,
                COALESCE(
                    GREATEST(
                        max(status_at) FILTER (
                            WHERE status NOT IN ('queued', 'running')
                        ),
                        max((meta->>'lease_until')::timestamptz) FILTER (
                            WHERE status = 'running'
                              AND (meta->>'lease_until') IS NOT NULL
                        )
                    ) > now() - (%(debounce)s || ' seconds')::interval,
                    false
                ) AS recent_life
              FROM inproc
            """,
        {"mins": stall_minutes, "debounce": debounce_seconds},
    ).fetchone()


def parked_child_still_blocks(
    *,
    parent_alias: str,
    child_alias: str,
    replan_bypass_sql: str,
    hard_block_sql: str,
    replan_cooldown: str,
    unchanged_slowpoll: str,
) -> str:
    """Return SQL boolean filter. Reads meta keys: job_type. Also reads ref_tags, refs, tags."""
    return f"""(
           NOT EXISTS (
               SELECT 1 FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                WHERE rt2.ref_id = {child_alias}.ref_id
                  AND t2.namespace = 'OPEN'
                  AND {replan_bypass_sql}
           )
           OR EXISTS (
               SELECT 1 FROM ref_tags rt3 JOIN tags t3 ON t3.tag_id = rt3.tag_id
                WHERE rt3.ref_id = {child_alias}.ref_id
                  AND t3.namespace = 'OPEN'
                  AND {hard_block_sql}
           )
           OR EXISTS (
               SELECT 1 FROM refs j
                WHERE j.parent_id = {parent_alias}.ref_id
                  AND j.kind = 'job'
                  AND j.retired_at IS NULL
                  AND j.meta->>'job_type' = 'plan_tick'
                  AND j.created_at > now() - interval '{replan_cooldown}'
           )
           OR EXISTS (
               SELECT 1 FROM refs j2
                WHERE j2.parent_id = {parent_alias}.ref_id
                  AND j2.kind = 'job'
                  AND j2.retired_at IS NULL
                  AND j2.meta->>'job_type' = 'plan_tick'
                  AND j2.created_at > now() - interval '{unchanged_slowpoll}'
                  AND {child_alias}.updated_at <= GREATEST(
                          j2.created_at,
                          COALESCE((SELECT max(jt.created_at) FROM ref_tags jt
                                     WHERE jt.ref_id = j2.ref_id), j2.created_at))
                  AND NOT EXISTS (
                      SELECT 1 FROM ref_tags ct
                       WHERE ct.ref_id = {child_alias}.ref_id
                         AND ct.created_at > GREATEST(
                              j2.created_at,
                              COALESCE((SELECT max(jt2.created_at) FROM ref_tags jt2
                                         WHERE jt2.ref_id = j2.ref_id), j2.created_at))
                  )
           )
       )"""


def quest_board_job_meta(
    conn: Connection | Cursor, *, job_ids: Sequence[int], visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads meta keys: none. Also reads refs."""
    return conn.execute(
        "SELECT ref_id, meta FROM refs WHERE ref_id = ANY(%s) AND " + visibility_sql,
        (job_ids,),
    ).fetchall()


def quest_board_job_ancestors(
    conn: Connection | Cursor,
    *,
    job_ids: Sequence[int],
    max_depth: int,
    job_visibility_sql: str,
    parent_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Return job_id, todo ref_id, depth. Reads meta keys: none. Also reads refs."""
    return conn.execute(
        f"""
        WITH RECURSIVE up(job_id, ref_id, depth) AS (
            SELECT j.ref_id, p.ref_id, 1
              FROM refs j
              JOIN refs p ON p.ref_id = j.parent_id
             WHERE j.ref_id = ANY(%s)
               AND {job_visibility_sql}
               AND p.kind = 'todo' AND p.retired_at IS NULL
               AND {parent_visibility_sql}
            UNION ALL
            SELECT u.job_id, p.ref_id, u.depth + 1
              FROM up u
              JOIN refs cur ON cur.ref_id = u.ref_id
              JOIN refs p ON p.ref_id = cur.parent_id
             WHERE p.kind = 'todo' AND p.retired_at IS NULL
               AND {parent_visibility_sql}
               AND u.depth < %s
        )
        SELECT job_id, ref_id, depth FROM up
        """,
        (job_ids, max_depth),
    ).fetchall()


def board_job_placement(
    conn: Connection | Cursor, *, job_ids: Sequence[int], visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, lane, model, lease_host. Reads meta keys: lane, model, lease_host. Also reads refs."""
    return conn.execute(
        "SELECT ref_id, meta->>'lane', meta->>'model', meta->>'lease_host' "
        "FROM refs WHERE ref_id = ANY(%s) AND " + visibility_sql,
        (job_ids,),
    ).fetchall()


def board_job_meta(
    conn: Connection | Cursor, *, job_ids: Sequence[int], visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads meta keys: none. Also reads refs."""
    return conn.execute(
        "SELECT ref_id, meta FROM refs WHERE ref_id = ANY(%s) AND " + visibility_sql,
        (job_ids,),
    ).fetchall()


def board_job_lanes(
    conn: Connection | Cursor, *, job_ids: Sequence[int], visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Return parent_id, lane. Reads meta keys: lane. Also reads refs."""
    return conn.execute(
        "SELECT DISTINCT ON (parent_id) parent_id, meta->>'lane' "
        "FROM refs WHERE ref_id = ANY(%s) AND parent_id IS NOT NULL AND "
        + visibility_sql
        + " ORDER BY parent_id, created_at DESC, ref_id DESC",
        (job_ids,),
    ).fetchall()


def board_job_chunk_heads(
    conn: Connection | Cursor, *, job_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, chunk_kind and latest text per summary/event kind. Reads no meta
    keys; also reads chunks.
    """
    return conn.execute(
        """
            SELECT DISTINCT ON (c.ref_id, c.chunk_kind)
                   c.ref_id, c.chunk_kind, c.text
              FROM chunks c
             WHERE c.ref_id = ANY(%s)
               AND c.chunk_kind IN ('job_summary', 'job_event')
             ORDER BY c.ref_id, c.chunk_kind, c.ord DESC
            """,
        (job_ids,),
    ).fetchall()
