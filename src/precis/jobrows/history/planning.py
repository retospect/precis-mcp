"""Job-row history planning SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor


def last_quest_tick_event(
    conn: Connection | Cursor, *, quest_id: int
) -> tuple[Any, ...] | None:
    """Return max job-event created_at. Reads meta keys: job_type, params.quest_id. Also reads chunks, refs."""
    return conn.execute(
        "SELECT MAX(c.created_at) FROM chunks c "
        "JOIN refs j ON j.ref_id = c.ref_id "
        "WHERE j.kind = 'job' AND j.retired_at IS NULL "
        "AND j.meta->>'job_type' = 'quest_tick' "
        "AND (j.meta #>> '{params,quest_id}')::bigint = %s "
        "AND c.chunk_kind = 'job_event'",
        (quest_id,),
    ).fetchone()


def failed_rest_history(
    conn: Connection | Cursor, *, idem_key: str
) -> list[tuple[Any, ...]]:
    """Return status, age_s. Reads meta keys: idem_key, executor. Also reads ref_tags, refs, tags.

    Decides: cooldown after a failed rest, from finished jobs; on an empty table: none
    """
    return conn.execute(
        """
                SELECT
                    (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                      LIMIT 1) AS status,
                    (SELECT EXTRACT(EPOCH FROM (now() - rt.created_at))::float
                       FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                      LIMIT 1) AS age_s
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.retired_at IS NULL
                   AND r.meta->>'idem_key' = %s
                   AND r.meta->>'executor' = 'coordinator'
                 ORDER BY r.ref_id DESC
                 LIMIT 50
                """,
        (idem_key,),
    ).fetchall()


def dry_rest_history(
    conn: Connection | Cursor, *, idem_key: str
) -> list[tuple[Any, ...]]:
    """Return status, age_s, rest_reason. Reads meta keys: rest_reason, idem_key, executor. Also reads ref_tags, refs, tags.

    Decides: cooldown after a dry rest, from finished jobs; on an empty table: none
    """
    return conn.execute(
        """
                SELECT
                    (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                      LIMIT 1) AS status,
                    (SELECT EXTRACT(EPOCH FROM (now() - rt.created_at))::float
                       FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                      LIMIT 1) AS age_s,
                    r.meta->>'rest_reason' AS rest_reason
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.retired_at IS NULL
                   AND r.meta->>'idem_key' = %s
                   AND r.meta->>'executor' = 'coordinator'
                 ORDER BY r.ref_id DESC
                 LIMIT 50
                """,
        (idem_key,),
    ).fetchall()


def latest_dry_rest(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return status, age_s, rest_reason. Reads meta keys: rest_reason, idem_key, executor. Also reads ref_tags, refs, tags.

    Decides: escalation after repeated dry rests, from finished jobs; on an empty table: none
    """
    return conn.execute(
        """
                SELECT
                    (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                      LIMIT 1) AS status,
                    (SELECT EXTRACT(EPOCH FROM (now() - rt.created_at))::float
                       FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                      LIMIT 1) AS age_s,
                    r.meta->>'rest_reason' AS rest_reason
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.retired_at IS NULL
                   AND r.meta->>'idem_key' = %s
                   AND r.meta->>'executor' = 'coordinator'
                 ORDER BY r.ref_id DESC
                 LIMIT 1
                """,
        (idem_key,),
    ).fetchone()


def simulation_jobs(
    conn: Connection | Cursor,
    *,
    candidate_ids: Sequence[int],
    job_types: Sequence[str],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, job_type, parent_id, created_at, status. Reads meta keys: job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        "SELECT j.ref_id, j.meta->>'job_type', j.parent_id, j.created_at, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "   WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS' "
        "   ORDER BY rt.ref_id DESC LIMIT 1) AS status "
        "FROM refs j "
        "WHERE j.kind = 'job' AND j.retired_at IS NULL "
        "AND j.parent_id = ANY(%s) AND j.meta->>'job_type' = ANY(%s) "
        "ORDER BY j.created_at DESC LIMIT %s",
        (candidate_ids, job_types, limit),
    ).fetchall()


def latest_quest_tick(
    conn: Connection | Cursor, *, quest_id: int
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta keys: job_type, params.quest_id. Also reads refs."""
    return conn.execute(
        "SELECT ref_id FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = 'quest_tick' "
        "AND (meta #>> '{params,quest_id}')::bigint = %s "
        "ORDER BY ref_id DESC LIMIT 1",
        (quest_id,),
    ).fetchone()


def succeeded_child_artifact(
    conn: Connection | Cursor, *, parent_id: int
) -> tuple[Any, ...] | None:
    """Return one when a child succeeded. Reads meta keys: none. Also reads ref_tags, refs, tags.

    Decides: a worker may close a todo on the evidence of a succeeded child job, from finished jobs; on an empty table: that evidence is gone for work done before the window
    """
    return conn.execute(
        """
            SELECT 1 FROM refs c
              JOIN ref_tags rt ON rt.ref_id = c.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE c.parent_id = %s
               AND c.kind = 'job'
               AND c.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'succeeded'
             LIMIT 1
            """,
        (parent_id,),
    ).fetchone()


def gripe_lanes(
    conn: Connection | Cursor,
    *,
    gripe_ids: Sequence[int],
    job_visibility_sql: str,
    parent_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Return parent_id, lane. Reads meta keys: lane. Also reads refs."""
    return conn.execute(
        "SELECT DISTINCT ON (parent_id) parent_id, meta->>'lane' "
        "FROM refs WHERE parent_id = ANY(%s) AND kind = 'job' "
        "AND retired_at IS NULL "
        f"AND {job_visibility_sql} "
        f"AND {parent_visibility_sql} "
        "ORDER BY parent_id, created_at DESC, ref_id DESC",
        (gripe_ids,),
    ).fetchall()


def succeeded_child_job(
    conn: Connection | Cursor, *, parent_id: int
) -> tuple[Any, ...] | None:
    """Return one when a child succeeded. Reads meta keys: none. Also reads ref_tags, refs, tags.

    Decides: a todo closes when a child job succeeded, from finished jobs; on an empty table: not satisfied
    """
    return conn.execute(
        """
            SELECT 1 FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.parent_id = %s
               AND r.kind = 'job'
               AND r.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'succeeded'
             LIMIT 1
            """,
        (parent_id,),
    ).fetchone()


def succeeded_requested_job(
    conn: Connection | Cursor, *, source_id: int
) -> tuple[Any, ...] | None:
    """Return one when a requested job succeeded. Reads meta keys: none. Also reads links, ref_tags, refs, tags.

    Decides: whether a requested job succeeded, from finished jobs; on an empty table: not satisfied
    """
    return conn.execute(
        """
            SELECT 1
              FROM links l
              JOIN refs j ON j.ref_id = l.dst_ref_id
              JOIN ref_tags rt ON rt.ref_id = j.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE l.src_ref_id = %s
               AND l.relation = 'requested'
               AND j.kind = 'job'
               AND j.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'succeeded'
             LIMIT 1
            """,
        (source_id,),
    ).fetchone()


def strategic_dashboard(
    conn: Connection | Cursor,
    *,
    terminal_job_statuses: Sequence[str],
    todo_root_sql: str,
    doable_exclusion_sql: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, title, subtree_size, picks_7d, desc_total, desc_open, desc_job_open, desc_decision_pending. Reads meta keys: rotation_root. Also reads ref_events, ref_tags, refs, tags."""
    return conn.execute(
        f"""
            WITH RECURSIVE
              strat AS (
                SELECT r.ref_id, r.title
                  FROM refs r
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {todo_root_sql}
                   AND COALESCE((r.meta->>'rotation_root')::boolean, false)
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                          AND t.value IN ('done', 'won''t-do')
                   )
              ),
              subtree AS (
                SELECT s.ref_id AS ref_id, s.ref_id AS strategic_id FROM strat s
                UNION ALL
                SELECT r.ref_id, st.strategic_id
                  FROM refs r JOIN subtree st ON r.parent_id = st.ref_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
              )
            SELECT s.ref_id, s.title,
                   (SELECT count(*) FROM subtree st WHERE st.strategic_id = s.ref_id) AS subtree_size,
                   (SELECT count(*) FROM ref_events e
                     WHERE e.ref_id IN (SELECT st.ref_id FROM subtree st WHERE st.strategic_id = s.ref_id)
                       AND e.event = 'status:done'
                       AND e.ts >= now() - interval '7 days') AS picks_7d,
                   (SELECT count(*) FROM subtree st
                     WHERE st.strategic_id = s.ref_id AND st.ref_id <> s.ref_id) AS desc_total,
                   (SELECT count(*) FROM subtree st
                     WHERE st.strategic_id = s.ref_id AND st.ref_id <> s.ref_id
                       AND NOT EXISTS (
                           SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = st.ref_id AND t.namespace = 'STATUS'
                              AND t.value IN ('done', 'won''t-do')
                       )) AS desc_open,
                   (SELECT count(*) FROM refs j
                     WHERE j.kind = 'job' AND j.retired_at IS NULL
                       AND j.parent_id IN (
                           SELECT st.ref_id FROM subtree st WHERE st.strategic_id = s.ref_id
                       )
                       AND NOT EXISTS (
                           SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                              AND t.value = ANY(%(job_terminal)s)
                       )) AS desc_job_open,
                   (SELECT count(*) FROM subtree st
                     WHERE st.strategic_id = s.ref_id AND st.ref_id <> s.ref_id
                       AND EXISTS (
                           SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = st.ref_id AND t.namespace = 'OPEN'
                              AND {doable_exclusion_sql}
                       )) AS desc_decision_pending
              FROM strat s
             ORDER BY s.ref_id
            """,
        {"job_terminal": terminal_job_statuses},
    ).fetchall()


def plan_tick_spins(
    conn: Connection | Cursor, *, threshold: int
) -> list[tuple[Any, ...]]:
    """Return parent_id, parent title, n. Reads meta keys: job_type. Also reads refs.

    Decides: ticks per todo in a window, from finished jobs; on an empty table: quiet
    """
    return conn.execute(
        """
            SELECT j.parent_id, p.title, count(*)::int AS n
              FROM refs j
              JOIN refs p ON p.ref_id = j.parent_id
             WHERE j.kind = 'job'
               AND j.meta->>'job_type' = 'plan_tick'
               AND j.created_at > now() - interval '24 hours'
               AND j.parent_id IS NOT NULL
               AND p.retired_at IS NULL
             GROUP BY j.parent_id, p.title
            HAVING count(*) > %s
             ORDER BY count(*) DESC
             LIMIT 50
            """,
        (threshold,),
    ).fetchall()


def quest_loop_failures(
    conn: Connection | Cursor, *, threshold: int
) -> list[tuple[Any, ...]]:
    """Return parent_id, quest title, n, last_failed. Reads meta keys: job_type. Also reads ref_tags, refs, tags.

    Decides: failures in a window, from finished jobs; on an empty table: quiet
    """
    return conn.execute(
        """
            SELECT j.parent_id, q.title, count(*)::int AS n,
                   max(rt.created_at) AS last_failed
              FROM refs j
              JOIN refs q ON q.ref_id = j.parent_id
              JOIN ref_tags rt ON rt.ref_id = j.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE j.kind = 'job'
               AND j.retired_at IS NULL
               AND j.meta->>'job_type' = 'quest_tick'
               AND j.parent_id IS NOT NULL
               AND q.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'failed'
               AND rt.created_at > now() - interval '24 hours'
             GROUP BY j.parent_id, q.title
            HAVING count(*) > %s
             ORDER BY count(*) DESC
             LIMIT 50
            """,
        (threshold,),
    ).fetchall()


def orphaned_quest_coordinators(
    conn: Connection | Cursor, *, stale: str
) -> list[tuple[Any, ...]]:
    """Return coord_id, quest title, job_id, status_at. Reads meta keys: job_type, executor. Also reads ref_tags, refs, tags.

    Decides: newest job per coordinator, from finished jobs; on an empty table: quiet
    """
    return conn.execute(
        """
            WITH newest AS (
                SELECT DISTINCT ON (j.parent_id)
                       j.parent_id AS coord_id, j.ref_id AS job_id,
                       t.value AS status, rt.created_at AS status_at
                  FROM refs j
                  JOIN ref_tags rt ON rt.ref_id = j.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
                 WHERE j.kind = 'job' AND j.retired_at IS NULL
                   AND j.meta->>'job_type' = 'quest_tick'
                   AND j.meta->>'executor' = 'coordinator'
                   AND j.parent_id IS NOT NULL
                 ORDER BY j.parent_id, j.ref_id DESC
            )
            SELECT n.coord_id, q.title, n.job_id, n.status_at
              FROM newest n
              JOIN refs q ON q.ref_id = n.coord_id
             WHERE q.kind = 'quest' AND q.retired_at IS NULL
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = q.ref_id
                      AND t.namespace = 'STATUS' AND t.value = 'active'
               )
               AND n.status = 'failed'
               AND n.status_at < now() - %(stale)s::interval
             ORDER BY n.coord_id
             LIMIT 50
            """,
        {"stale": stale},
    ).fetchall()


def orphaned_plan_coordinators(
    conn: Connection | Cursor, *, stale: str
) -> list[tuple[Any, ...]]:
    """Return coord_id, todo title, job_id, status_at. Reads meta keys: job_type,
    and the parent todo's llm_tier. Also reads ref_tags, refs, tags.

    Decides: newest job per coordinator, from finished jobs; on an empty table: quiet
    """
    return conn.execute(
        """
            WITH newest AS (
                SELECT DISTINCT ON (j.parent_id)
                       j.parent_id AS coord_id, j.ref_id AS job_id,
                       t.value AS status, rt.created_at AS status_at
                  FROM refs j
                  JOIN ref_tags rt ON rt.ref_id = j.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
                 WHERE j.kind = 'job' AND j.retired_at IS NULL
                   AND j.meta->>'job_type' = 'plan_tick'
                   AND j.parent_id IS NOT NULL
                 ORDER BY j.parent_id, j.ref_id DESC
            )
            SELECT n.coord_id, p.title, n.job_id, n.status_at
              FROM newest n
              JOIN refs p ON p.ref_id = n.coord_id
             WHERE p.kind = 'todo' AND p.retired_at IS NULL
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = p.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) IN ('open', 'doing')
               AND (p.meta ? 'llm_tier')
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = p.ref_id AND t.namespace = 'OPEN'
                      AND (
                           t.value = 'halt'
                        OR t.value LIKE 'halt:%%'
                        OR t.value LIKE 'child-failed:%%'
                      )
               )
               AND n.status = 'failed'
               AND n.status_at < now() - %(stale)s::interval
             ORDER BY n.coord_id
             LIMIT 50
            """,
        {"stale": stale},
    ).fetchall()


def embed_lane_stalled(
    conn: Connection | Cursor, *, window_minutes: int
) -> tuple[Any, ...] | None:
    """Return n_queued, n_recent_succeeded. Reads meta keys: job_type. Also reads ref_tags, refs, tags.

    Decides: queued against succeeded in a window, from finished jobs; on an empty table: quiet
    """
    return conn.execute(
        """
            SELECT
                count(*) FILTER (WHERE t.value = 'queued')::int AS n_queued,
                count(*) FILTER (
                    WHERE t.value = 'succeeded'
                      AND rt.created_at > now() - (%(mins)s || ' minutes')::interval
                )::int AS n_recent_succeeded
              FROM refs j
              JOIN ref_tags rt ON rt.ref_id = j.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE j.kind = 'job'
               AND j.retired_at IS NULL
               AND j.meta->>'job_type' = 'embed_batch'
               AND t.namespace = 'STATUS'
            """,
        {"mins": window_minutes},
    ).fetchone()


def lane_skipping(
    conn: Connection | Cursor, *, window_hours: int, min_cancelled: int, ratio: float
) -> list[tuple[Any, ...]]:
    """Return job_type, n_cancelled, n_succeeded, last_event. Reads meta keys: job_type. Also reads chunks, ref_tags, refs, tags.

    Decides: cancelled against succeeded per lane, from finished jobs; on an empty table: quiet
    """
    return conn.execute(
        """
            WITH outcomes AS (
                SELECT j.ref_id, j.meta->>'job_type' AS job_type, t.value AS status,
                       rt.created_at AS at
                  FROM refs j
                  JOIN ref_tags rt ON rt.ref_id = j.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE j.kind = 'job'
                   AND j.retired_at IS NULL
                   AND t.namespace = 'STATUS'
                   AND t.value IN ('cancelled', 'succeeded')
                   AND rt.created_at > now() - (%(hours)s || ' hours')::interval
            ),
            per_type AS (
                SELECT job_type,
                       count(*) FILTER (WHERE status = 'cancelled')::int AS n_cancelled,
                       count(*) FILTER (WHERE status = 'succeeded')::int AS n_succeeded,
                       (array_agg(ref_id ORDER BY at DESC)
                          FILTER (WHERE status = 'cancelled'))[1] AS newest_cancelled
                  FROM outcomes
                 WHERE job_type IS NOT NULL
                 GROUP BY job_type
            )
            SELECT p.job_type, p.n_cancelled, p.n_succeeded,
                   (SELECT c.text FROM chunks c
                     WHERE c.ref_id = p.newest_cancelled
                       AND c.retired_at IS NULL
                       AND c.chunk_kind = 'job_event'
                     ORDER BY c.created_at DESC LIMIT 1) AS last_event
              FROM per_type p
             WHERE p.n_cancelled >= %(min_cancelled)s
               AND p.n_cancelled >= %(ratio)s * p.n_succeeded
             ORDER BY p.n_cancelled DESC
             LIMIT 50
            """,
        {"hours": window_hours, "min_cancelled": min_cancelled, "ratio": ratio},
    ).fetchall()


def open_previous_tick(
    conn: Connection | Cursor,
    *,
    parent_id: int,
    stuck_age: str,
    settled_job_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Return one when a previous tick remains unfinished. Reads meta keys:
    spawned_for_tick on tick todos. Also reads ref_tags, refs, tags.

    Decides: whether the previous tick still has an unfinished child, from finished jobs; on an empty table: a recent open tick with no job still blocks; otherwise no unfinished child
    """
    return conn.execute(
        """
        SELECT 1 FROM refs c
         WHERE c.parent_id = %s
           AND c.retired_at IS NULL
           AND c.meta ? 'spawned_for_tick'
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open'
               ) NOT IN ('done', 'won''t-do', 'auto-timeout', 'failed')
           -- A tick whose child job failed bubbles a ``child-failed:*``
           -- open tag and stays STATUS:open; that is terminal-for-
           -- scheduling, not in-flight. Don't let it block the cadence.
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = c.ref_id
                    AND t.namespace = 'OPEN'
                    AND t.value LIKE 'child-failed:%%'
               )
           -- A still-open child older than ``stuck_hours`` is orphaned
           -- (see docstring), not in-flight progress — exclude it so it
           -- can't wedge the cadence forever.
           AND c.created_at >= now() - %s::interval
           -- The tick's work is still owed or in flight — any of:
           -- no job minted under the child yet (dispatch pending); a
           -- job that isn't settled (queued/running, or cancelled —
           -- dispatch re-mints that work under this same todo); or a
           -- live kind='todo' child (the child_job_succeeded
           -- completion guard). Once every child job is settled and no
           -- live todo remains, the tick is settled even while the
           -- todo still reads STATUS:open — the auto_check flip that
           -- closes it is a sampled sweep and can lag the job's own
           -- terminal write (gr592215).
           AND (
                 NOT EXISTS (
                     SELECT 1 FROM refs j
                      WHERE j.parent_id = c.ref_id
                        AND j.kind = 'job'
                        AND j.retired_at IS NULL
                 )
                 OR EXISTS (
                     SELECT 1 FROM refs j
                      WHERE j.parent_id = c.ref_id
                        AND j.kind = 'job'
                        AND j.retired_at IS NULL
                        AND COALESCE(
                              (SELECT t.value
                                 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                                WHERE rt.ref_id = j.ref_id
                                  AND t.namespace = 'STATUS' LIMIT 1),
                              'open'
                            ) <> ALL(%s)
                 )
                 OR EXISTS (
                     SELECT 1 FROM refs ct
                      WHERE ct.parent_id = c.ref_id
                        AND ct.kind = 'todo'
                        AND ct.retired_at IS NULL
                        AND COALESCE(
                              (SELECT t.value
                                 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                                WHERE rt.ref_id = ct.ref_id
                                  AND t.namespace = 'STATUS' LIMIT 1),
                              'open'
                            ) NOT IN ('done', 'won''t-do')
                 )
               )
         LIMIT 1
        """,
        (parent_id, stuck_age, settled_job_statuses),
    ).fetchone()


#: The "tick instance settled and closeable" WHERE clauses, over a
#: spawned child aliased ``c`` — the same judgement
#: :func:`_has_open_previous_tick_conn` makes for collision-skip,
#: inverted into a row filter: only the minted ``open`` STATUS is a
#: close candidate (an operator's ``doing``/``blocked``/``paused`` —
#: or an already-terminal tag — wins over hygiene); ≥1 ``kind='job'``
#: was minted under it; every minted job is settled
#: (:data:`_TICK_SETTLED_JOB_STATUSES` — ``cancelled`` keeps the work
#: owed since dispatch re-mints it); and no ``kind='todo'`` child of
#: the tick is still live (the ``child_job_succeeded`` completion
#: guard). Carries one ``<> ALL(%s)`` placeholder for the settled
#: status list.
_TICK_SETTLED_CHILD_SQL = """
           AND c.meta ? 'spawned_for_tick'
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open'
               ) = 'open'
           -- Owner signals on the tick itself also win over hygiene:
           -- an ``ask-user``/``halt`` open tag keeps the instance
           -- operator-owned. (``child-failed:`` is deliberately NOT
           -- here — a failed tick closes ``won't-do``; the attention
           -- view already hides terminal parents.)
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = c.ref_id
                    AND t.namespace = 'OPEN'
                    AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%'
                         OR t.value = 'halt' OR t.value LIKE 'halt:%%')
               )
           AND EXISTS (
                 SELECT 1 FROM refs j
                  WHERE j.parent_id = c.ref_id
                    AND j.kind = 'job'
                    AND j.retired_at IS NULL
               )
           AND NOT EXISTS (
                 SELECT 1 FROM refs j
                  WHERE j.parent_id = c.ref_id
                    AND j.kind = 'job'
                    AND j.retired_at IS NULL
                    AND COALESCE(
                          (SELECT t.value
                             FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = j.ref_id
                              AND t.namespace = 'STATUS' LIMIT 1),
                          'open'
                        ) <> ALL(%s)
               )
           AND NOT EXISTS (
                 SELECT 1 FROM refs ct
                  WHERE ct.parent_id = c.ref_id
                    AND ct.kind = 'todo'
                    AND ct.retired_at IS NULL
                    AND COALESCE(
                          (SELECT t.value
                             FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = ct.ref_id
                              AND t.namespace = 'STATUS' LIMIT 1),
                          'open'
                        ) NOT IN ('done', 'won''t-do')
               )
"""


#: The ``succeeded``-or-not column both close queries share: whether
#: any job under the tick went ``STATUS:succeeded`` — ``True`` closes
#: the tick ``done``, ``False`` (all jobs failed) closes it
#: ``won't-do``.
_TICK_HAD_SUCCESS_SQL = """
               EXISTS (
                     SELECT 1 FROM refs j
                       JOIN ref_tags rt ON rt.ref_id = j.ref_id
                       JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE j.parent_id = c.ref_id AND j.kind = 'job'
                        AND j.retired_at IS NULL
                        AND t.namespace = 'STATUS' AND t.value = 'succeeded'
                   )
"""


def settled_tick_children(
    conn: Connection | Cursor, *, parent_id: int, settled_job_statuses: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return ref_id, stamp, succeeded. Reads meta keys: spawned_for_tick
    on tick todos. Also reads refs, ref_tags and tags, including child todos.

    Decides: whether a spawned tick's child job settled, from finished jobs; on an empty table: no settled tick child
    """
    return conn.execute(
        f"""
        SELECT c.ref_id, c.meta->>'spawned_for_tick' AS stamp,
               {_TICK_HAD_SUCCESS_SQL} AS succeeded
          FROM refs c
         WHERE c.parent_id = %s
           AND c.kind = 'todo' AND c.retired_at IS NULL
{_TICK_SETTLED_CHILD_SQL}
         ORDER BY c.ref_id
         FOR UPDATE OF c SKIP LOCKED
        """,
        (parent_id, settled_job_statuses),
    ).fetchall()


def settled_tick_instances(
    conn: Connection | Cursor,
    *,
    after_id: int,
    settled_job_statuses: Sequence[str],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Return ref_id, stamp, rec_id, cron, succeeded. Reads meta keys:
    spawned_for_tick and schedule.cron on todos. Also reads refs, ref_tags
    and tags, including child and recurring todos.

    Decides: whether a spawned tick's child job settled, from finished jobs; on an empty table: no settled tick child
    """
    return conn.execute(
        f"""
                SELECT c.ref_id, c.meta->>'spawned_for_tick' AS stamp,
                       p.ref_id AS rec_id,
                       p.meta->'schedule'->>'cron' AS cron,
                       {_TICK_HAD_SUCCESS_SQL} AS succeeded
                  FROM refs c JOIN refs p ON p.ref_id = c.parent_id
                 WHERE c.ref_id > %s
                   AND c.kind = 'todo' AND c.retired_at IS NULL
                   AND p.kind = 'todo'
                   AND p.meta->'schedule' ? 'cron'
{_TICK_SETTLED_CHILD_SQL}
                 ORDER BY c.ref_id
                 LIMIT %s
                 FOR UPDATE OF c SKIP LOCKED
                """,
        (after_id, settled_job_statuses, limit),
    ).fetchall()


def todo_job_subtree(
    conn: Connection | Cursor,
    *,
    root_id: int,
    root_visibility_sql: str,
    child_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_id, title, depth, kind. Reads no meta keys.
    Also reads todo refs throughout the mixed todo/job subtree.
    """
    return conn.execute(
        f"""
            WITH RECURSIVE walk(ref_id, parent_id, title, depth, kind) AS (
                SELECT ref_id, parent_id, title, 0, kind
                  FROM refs WHERE ref_id = %s
                              AND kind = 'todo'
                              AND retired_at IS NULL
                              AND {root_visibility_sql}
                UNION ALL
                SELECT r.ref_id, r.parent_id, r.title, w.depth + 1, r.kind
                  FROM refs r
                  JOIN walk w ON r.parent_id = w.ref_id
                 WHERE r.kind IN ('todo', 'job')
                   AND r.retired_at IS NULL
                   AND {child_visibility_sql}
                   AND w.depth < 10
            )
            SELECT ref_id, parent_id, title, depth, kind FROM walk
             ORDER BY depth, ref_id
            """,
        (root_id,),
    ).fetchall()


def release_subtree(
    conn: Connection | Cursor,
    *,
    root_id: int,
    root_visibility_sql: str,
    child_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_id, kind, title, meta, created_at, updated_at.
    Returns whole meta without selecting keys. Also reads todo refs throughout
    the mixed todo/job subtree.
    """
    return conn.execute(
        f"""
            WITH RECURSIVE walk(ref_id, kind, depth) AS (
                SELECT ref_id, kind, 0 FROM refs
                 WHERE ref_id = %s AND kind = 'todo' AND retired_at IS NULL
                   AND {root_visibility_sql}
                UNION ALL
                SELECT r.ref_id, r.kind, w.depth + 1
                  FROM refs r JOIN walk w ON r.parent_id = w.ref_id
                 WHERE r.kind IN ('todo', 'job') AND r.retired_at IS NULL
                   AND {child_visibility_sql}
                   AND w.kind = 'todo' AND w.depth < 10
            )
            SELECT r.ref_id, r.parent_id, r.kind, r.title, r.meta,
                   r.created_at, r.updated_at
              FROM walk w JOIN refs r USING (ref_id)
             ORDER BY r.ref_id
            """,
        (root_id,),
    ).fetchall()


def tree_ring_children(
    conn: Connection | Cursor, *, parent_id: int, visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, title. Reads no meta keys. Also reads child todo refs."""
    return conn.execute(
        "SELECT ref_id, title FROM refs WHERE parent_id = %s"
        " AND kind IN ('todo', 'job') AND retired_at IS NULL AND "
        + visibility_sql
        + " ORDER BY COALESCE(prio, 5), ref_id",
        (parent_id,),
    ).fetchall()


def planner_children_status(
    conn: Connection | Cursor, *, parent_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, kind, title, status and last_result. Reads chunk meta chunk_kind; no ref meta keys. Also reads todo refs, chunks, ref_tags and tags."""
    return conn.execute(
        """
            SELECT c.ref_id, c.kind, c.title,
                   (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1
                   ) AS status,
                   (SELECT ch.text FROM chunks ch
                     WHERE ch.ref_id = c.ref_id
                       AND ch.meta->>'chunk_kind' = 'job_result'
                     ORDER BY ch.ord DESC LIMIT 1
                   ) AS last_result
              FROM refs c
             WHERE c.parent_id = %s
               AND c.retired_at IS NULL
               AND c.kind IN ('todo', 'job')
             ORDER BY c.ref_id
            """,
        (parent_id,),
    ).fetchall()


def latest_job_event_reasons(
    conn: Connection | Cursor, *, job_ids: Sequence[int], visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Return ref_id and latest job_event text under the supplied visibility predicate.
    Reads no meta keys; also reads chunks, ref_tags and tags through the supplied
    visibility predicate.
    """
    return conn.execute(
        f"""
            SELECT DISTINCT ON (c.ref_id) c.ref_id, c.text
              FROM chunks c
             WHERE c.ref_id = ANY(%s)
               AND {visibility_sql}
               AND c.chunk_kind = 'job_event'
             ORDER BY c.ref_id, c.ord DESC
            """,
        (job_ids,),
    ).fetchall()
