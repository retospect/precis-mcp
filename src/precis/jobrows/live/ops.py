"""Job-row live ops SQL on the caller's connection and transaction."""

from typing import Any

from psycopg import Connection, Cursor


def fresh_status_job(
    conn: Connection | Cursor, *, job_type: str, fresh_seconds: float
) -> tuple[Any, ...] | None:
    """Return one when a fresh nonterminal job exists. Reads meta keys: job_type."""
    return conn.execute(
        """
        SELECT 1 FROM refs r
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'job_type' = %s
           AND r.created_at > now() - make_interval(secs => %s)
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open'
               ) NOT IN ('succeeded', 'failed', 'cancelled', 'timed-out')
         LIMIT 1
        """,
        (job_type, fresh_seconds),
    ).fetchone()


_LATEST_QUEST_LOOP_CTE = """
WITH active_quests AS (
    SELECT r.ref_id AS quest_id, rt.created_at AS active_since
      FROM refs r
      JOIN ref_tags rt ON rt.ref_id = r.ref_id
      JOIN tags t ON t.tag_id = rt.tag_id
     WHERE r.kind = 'quest' AND r.retired_at IS NULL
       AND t.namespace = 'STATUS' AND t.value = 'active'
), latest_loop AS (
    SELECT DISTINCT ON (aq.quest_id)
           aq.quest_id, aq.active_since,
           j.ref_id AS job_id, j.meta->>'rest_reason' AS rest_reason,
           jt.value AS job_status, jrt.created_at AS status_since,
           j.meta->'wake_when'->>'kind' AS wake_kind,
           j.meta->'wake_when'->'payload'->>'ts' AS wake_ts
      FROM active_quests aq
      LEFT JOIN refs j
        ON j.kind = 'job' AND j.retired_at IS NULL
       AND j.meta->>'idem_key' = 'quest_tick:' || aq.quest_id
       AND j.meta->>'executor' = 'coordinator'
      LEFT JOIN ref_tags jrt ON jrt.ref_id = j.ref_id
      LEFT JOIN tags jt ON jt.tag_id = jrt.tag_id AND jt.namespace = 'STATUS'
     -- A job's non-STATUS tags (e.g. reaped:reboot-orphan) also match jrt,
     -- landing extra rows with jt NULL; the NULLS LAST tie-break makes
     -- DISTINCT ON deterministically keep the row carrying the STATUS value.
     ORDER BY aq.quest_id, j.ref_id DESC, jt.value NULLS LAST
)
"""

_QUEST_RECONCILE_DEMAND_SQL = (
    _LATEST_QUEST_LOOP_CTE
    + """SELECT 1
  FROM latest_loop
 WHERE (
         job_id IS NULL
         AND active_since < now() - make_interval(secs => %(budget_s)s)
       )
    OR (
         job_status IN ('succeeded', 'cancelled')
         AND NOT (job_status = 'succeeded' AND rest_reason = 'dry')
         AND status_since < now() - make_interval(secs => %(budget_s)s)
       )
 LIMIT 1
"""
)

_QUEST_TICK_STALLED_SQL = (
    _LATEST_QUEST_LOOP_CTE
    + """SELECT quest_id, job_id, job_status,
       EXTRACT(EPOCH FROM (now() - CASE
           WHEN job_status = 'queued' THEN status_since
           ELSE to_timestamp(wake_ts::bigint)
       END)) / 60.0 AS stalled_min
  FROM latest_loop
 WHERE (
         job_status = 'queued'
         AND status_since < now() - make_interval(secs => %(budget_s)s)
       )
    OR (
         job_status = 'waiting_time' AND wake_kind = 'at_time'
         AND wake_ts ~ '^[0-9]+$'
         AND to_timestamp(wake_ts::bigint)
             < now() - make_interval(secs => %(budget_s)s)
       )
 ORDER BY quest_id
"""
)


def quest_reconcile_demand(
    conn: Connection | Cursor, *, budget_seconds: float
) -> tuple[Any, ...] | None:
    """Return one when a remintable quest loop is overdue. Reads meta keys: idem_key, executor, rest_reason, wake_when.kind, wake_when.payload.ts."""
    return conn.execute(
        _QUEST_RECONCILE_DEMAND_SQL,
        {"budget_s": budget_seconds},
    ).fetchone()


def stalled_quest_ticks(
    conn: Connection | Cursor, *, budget_seconds: float
) -> list[tuple[Any, ...]]:
    """Return quest_id, job_id, job_status, stalled_min. Reads meta keys: idem_key, executor, rest_reason, wake_when.kind, wake_when.payload.ts."""
    return conn.execute(
        _QUEST_TICK_STALLED_SQL,
        {"budget_s": budget_seconds},
    ).fetchall()


def triage_job_meta(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return title and whole meta for the parked job; caller reads job_type, params,
    executor, size, footprint_req, killed_memory, footprint, failure_class, error
    and image.
    """
    return conn.execute(
        "SELECT title, meta FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def triage_job_events(
    conn: Connection | Cursor, *, job_id: int, limit: int
) -> list[tuple[Any, ...]]:
    """Return live text chunks with nonnegative ord, newest first, for the parked job.
    Reads no meta keys; also reads chunks.
    """
    return conn.execute(
        "SELECT text FROM chunks WHERE ref_id = %s AND ord >= 0 "
        "AND retired_at IS NULL ORDER BY ord DESC LIMIT %s",
        (
            job_id,
            limit,
        ),
    ).fetchall()
