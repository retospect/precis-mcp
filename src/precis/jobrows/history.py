"""Job-row history SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from psycopg import Connection, Cursor


def predicted_rss_samples(
    conn: Connection | Cursor,
    *,
    job_type: str,
    size_name: str | None,
    size_value: str | None,
) -> tuple[Any, ...] | None:
    """Return p95, n. Reads meta keys: footprint, ru_maxrss_mb, job_type, size, name, value.

    Decides: p95 of measured memory per job type and size, all history (61,380 jobs carry a footprint), from finished jobs; on an empty table: None, "the claim then carries no memory reservation" (store/_jobs_ops.py:52) until min_samples runs finished
    """
    return conn.execute(
        "SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY "
        "         (meta->'footprint'->>'ru_maxrss_mb')::float) AS p95, "
        "       count(*)::int AS n "
        "  FROM refs "
        " WHERE kind = 'job' "
        "   AND meta->>'job_type' = %s "
        "   AND meta->'footprint'->>'ru_maxrss_mb' IS NOT NULL "
        "   AND meta->'size'->>'name' IS NOT DISTINCT FROM %s "
        "   AND meta->'size'->>'value' IS NOT DISTINCT FROM %s",
        (job_type, size_name, size_value),
    ).fetchone()


def latest_job_for_idem(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return ref_id, status, finished_at or timestamp fallback, error. Reads meta keys: finished_at, error, idem_key.

    Decides: newest job of a key, any state, in a window, from finished jobs; on an empty table: none, the guard lets one mint through
    """
    return conn.execute(
        """
        SELECT r.ref_id,
               (SELECT t.value
                  FROM ref_tags rt JOIN tags t USING (tag_id)
                 WHERE rt.ref_id = r.ref_id
                   AND t.namespace = 'STATUS'
                 LIMIT 1),
               COALESCE(r.meta->>'finished_at',
                        (r.updated_at AT TIME ZONE 'UTC')::text,
                        (r.created_at AT TIME ZONE 'UTC')::text),
               r.meta->>'error'
          FROM refs r
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'idem_key' = %s
         ORDER BY r.ref_id DESC
         LIMIT 1
        """,
        (idem_key,),
    ).fetchone()


def marked_mints_24h(
    conn: Connection | Cursor, *, job_type: str, meta_key: str, meta_value: str
) -> tuple[Any, ...] | None:
    """Return count. Reads meta keys: job_type.

    Decides: mints of a mark in 24 h (a cap), from finished jobs; on an empty table: counts from zero
    """
    return conn.execute(
        "SELECT count(*) FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = %s AND meta ->> %s = %s "
        "AND created_at > now() - interval '24 hours'",
        (job_type, meta_key, meta_value),
    ).fetchone()


def lane_seconds_in_window(
    conn: Connection | Cursor,
    *,
    running_status: str,
    window_seconds: float,
    status_namespace: str,
    executor: str,
    host: str,
    active_status: str,
    active_window_seconds: float,
    key: str,
) -> list[tuple[Any, ...]]:
    """Return lane, seconds. Reads meta keys: started_at, executor, lease_host.

    Decides: seconds used per lane in the fairness window, from finished jobs; on an empty table: zero for all
    """
    return conn.execute(
        f"""
        SELECT {key} AS lane,
               sum(GREATEST(0, EXTRACT(EPOCH FROM (
                   LEAST(CASE WHEN st.value = %s THEN now() ELSE st.stamp END,
                         now())
                   - GREATEST(COALESCE(
                         precis_try_timestamptz(r2.meta->>'started_at'),
                         st.stamp),
                       now() - make_interval(secs => %s))))))::float8
          FROM refs r2
          CROSS JOIN LATERAL (
                SELECT t2.value, rt2.created_at AS stamp
                  FROM ref_tags rt2 JOIN tags t2 USING (tag_id)
                 WHERE rt2.ref_id = r2.ref_id AND t2.namespace = %s
                 ORDER BY rt2.created_at DESC LIMIT 1
              ) st
         WHERE r2.kind = 'job' AND r2.retired_at IS NULL
           AND r2.meta->>'executor' = %s
           AND r2.meta->>'lease_host' = %s
           AND (st.value = %s
                OR st.stamp > now() - make_interval(secs => %s))
         GROUP BY 1
        """,
        (
            running_status,
            window_seconds,
            status_namespace,
            executor,
            host,
            active_status,
            active_window_seconds,
        ),
    ).fetchall()


def latest_stage_job(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return ref_id, meta, status. Reads meta keys: idem_key.

    Decides: newest stage job of a key, from finished jobs; on an empty table: none (no newest stage job)
    """
    return conn.execute(
        "SELECT r.ref_id, r.meta, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) "
        "FROM refs r WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "AND r.meta->>'idem_key' = %s ORDER BY r.ref_id DESC LIMIT 1",
        (idem_key,),
    ).fetchone()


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


def doctor_tick_minted(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return one when the key was minted. Reads meta keys: idem_key.

    Decides: doctor tick of this period minted, from finished jobs; on an empty table: minted once
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'idem_key' = %s LIMIT 1",
        (idem_key,),
    ).fetchone()


def weekly_report_minted(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return one when the key was minted. Reads meta keys: idem_key.

    Decides: weekly report of this week minted, from finished jobs; on an empty table: minted again for the current week
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind='job' AND meta->>'idem_key' = %s AND retired_at IS NULL",
        (idem_key,),
    ).fetchone()


def transient_retry_history(
    conn: Connection | Cursor, *, parent_id: int
) -> tuple[Any, ...] | None:
    """Return retry_after count, total count, max retry_after. Reads meta keys: retry_after.

    Decides: counts earlier retries of a job chain, from finished jobs; on an empty table: budget from zero
    """
    return conn.execute(
        r"""
        SELECT count(*) FILTER (WHERE j.meta ? 'retry_after'),
               count(*),
               max((j.meta->>'retry_after')::timestamptz)
          FROM ref_tags rt
          JOIN tags t ON t.tag_id = rt.tag_id
          LEFT JOIN refs j
            ON j.kind = 'job'
           AND j.ref_id = NULLIF(
                 substring(t.value FROM '^child-failed:(\d+)$'), ''
               )::int
         WHERE rt.ref_id = %s
           AND t.namespace = 'OPEN'
           AND t.value LIKE 'child-failed:%%'
        """,
        (parent_id,),
    ).fetchone()


def deterministic_failure_history(
    conn: Connection | Cursor, *, failure_class: str, parent_id: int
) -> tuple[Any, ...] | None:
    """Return matching failure count, total count, max error, max params.engine_token. Reads meta keys: failure_class, error, params, engine_token.

    Decides: counts earlier failures of one class, from finished jobs; on an empty table: from zero
    """
    return conn.execute(
        r"""
        SELECT count(*) FILTER (WHERE j.meta->>'failure_class' = %s),
               count(*),
               max(j.meta->>'error'),
               max(j.meta->'params'->>'engine_token')
          FROM ref_tags rt
          JOIN tags t ON t.tag_id = rt.tag_id
          LEFT JOIN refs j
            ON j.kind = 'job'
           AND j.ref_id = NULLIF(
                 substring(t.value FROM '^child-failed:(\d+)$'), ''
               )::int
         WHERE rt.ref_id = %s
           AND t.namespace = 'OPEN'
           AND t.value LIKE 'child-failed:%%'
        """,
        (failure_class, parent_id),
    ).fetchone()


def latest_garden_with_report(
    conn: Connection | Cursor, *, cutoff: datetime
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta keys: job_type, garden, started_at."""
    return conn.execute(
        "SELECT ref_id FROM refs WHERE kind = 'job' "
        "AND retired_at IS NULL AND meta->>'job_type' = 'graph_garden' "
        "AND meta ? 'garden' AND NOT (meta->'garden' ? 'skipped') "
        "AND COALESCE(precis_try_timestamptz(meta->>'started_at'), "
        "created_at) >= %s "
        "ORDER BY COALESCE(precis_try_timestamptz(meta->>'started_at'), "
        "created_at) DESC, ref_id DESC LIMIT 1",
        (cutoff,),
    ).fetchone()


def throughput_by_process(
    conn: Connection | Cursor, *, cutoff: datetime
) -> list[tuple[Any, ...]]:
    """Return host, process, started count, succeeded count, failed count, running count, max started. Reads meta keys: lease_host, lease_process, started_at."""
    return conn.execute(
        """
                WITH j AS (
                  SELECT COALESCE(r.meta->>'lease_host', '?')    AS host,
                         COALESCE(r.meta->>'lease_process', '?') AS process,
                         (r.meta->>'started_at')::timestamptz    AS started,
                         r.updated_at                            AS touched,
                         (SELECT t.value FROM ref_tags rt
                            JOIN tags t ON t.tag_id = rt.tag_id
                           WHERE rt.ref_id = r.ref_id
                             AND t.namespace = 'STATUS' LIMIT 1)  AS status
                    FROM refs r
                   WHERE r.kind = 'job' AND r.meta ? 'lease_host'
                )
                SELECT host, process,
                       count(*) FILTER (WHERE started >= %(cutoff)s),
                       count(*) FILTER (WHERE status = 'succeeded'
                                         AND touched >= %(cutoff)s),
                       count(*) FILTER (WHERE status = 'failed'
                                         AND touched >= %(cutoff)s),
                       count(*) FILTER (WHERE status = 'running'),
                       max(started)
                  FROM j
                 GROUP BY 1, 2
                HAVING count(*) FILTER (WHERE started >= %(cutoff)s
                                           OR touched >= %(cutoff)s
                                           OR status = 'running') > 0
                 ORDER BY 1, 2
                """,
        {"cutoff": cutoff},
    ).fetchall()


def queued_by_executor(
    conn: Connection | Cursor, *, claimable_statuses: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return executor, count. Reads meta keys: executor."""
    return conn.execute(
        """
                SELECT COALESCE(r.meta->>'executor', '?'), count(*)
                  FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND t.namespace = 'STATUS'
                   AND t.value = ANY(%s)
                 GROUP BY 1 ORDER BY 1
                """,
        (claimable_statuses,),
    ).fetchall()


def builds_by_process(
    conn: Connection | Cursor, *, cutoff: datetime
) -> list[tuple[Any, ...]]:
    """Return host, process, lease_code, jobs, last_seen. Reads meta keys: lease_host, lease_process, lease_code."""
    return conn.execute(
        """
                SELECT COALESCE(r.meta->>'lease_host', '?')    AS host,
                       COALESCE(r.meta->>'lease_process', '?') AS process,
                       r.meta->>'lease_code'                   AS lease_code,
                       count(*)                                AS jobs,
                       max(r.updated_at)                        AS last_seen
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.meta ? 'lease_code'
                   AND r.updated_at >= %(cutoff)s
                 GROUP BY 1, 2, 3
                 ORDER BY 1, 2, max(r.updated_at) DESC
                """,
        {"cutoff": cutoff},
    ).fetchall()


def recent_doctor_ticks(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return ref_id, started, status. Reads meta keys: started_at, job_type."""
    return conn.execute(
        """
                SELECT r.ref_id, r.meta->>'started_at' AS started,
                       (SELECT t.value FROM ref_tags rt
                          JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = r.ref_id
                           AND t.namespace = 'STATUS'
                         ORDER BY rt.tag_id DESC LIMIT 1) AS status
                  FROM refs r
                 WHERE r.kind = 'job'
                   AND r.meta->>'job_type' = 'doctor_tick'
                 ORDER BY r.created_at DESC
                 LIMIT 10
                """
    ).fetchall()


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


def job_footprint_summary(
    conn: Connection | Cursor, *, window_days: str | None
) -> list[tuple[Any, ...]]:
    """Return job_type, size_name, size_value, n, rss_p50_mb, rss_p95_mb, cpu_p50_s, cpu_p95_s. Reads meta keys: job_type, size.name, size.value, footprint.ru_maxrss_mb, footprint.cpu_s, finished_at."""
    sql = (
        "SELECT meta->>'job_type' AS job_type, "
        "       meta->'size'->>'name' AS size_name, "
        "       meta->'size'->>'value' AS size_value, "
        "       count(*)::int AS n, "
        "       percentile_cont(0.5) WITHIN GROUP (ORDER BY "
        "         (meta->'footprint'->>'ru_maxrss_mb')::float) AS rss_p50_mb, "
        "       percentile_cont(0.95) WITHIN GROUP (ORDER BY "
        "         (meta->'footprint'->>'ru_maxrss_mb')::float) AS rss_p95_mb, "
        "       percentile_cont(0.5) WITHIN GROUP (ORDER BY "
        "         (meta->'footprint'->>'cpu_s')::float) AS cpu_p50_s, "
        "       percentile_cont(0.95) WITHIN GROUP (ORDER BY "
        "         (meta->'footprint'->>'cpu_s')::float) AS cpu_p95_s "
        "FROM refs "
        "WHERE kind = 'job' "
        "  AND meta->'footprint'->>'ru_maxrss_mb' IS NOT NULL "
    )
    params: tuple[Any, ...] = ()
    if window_days is not None:
        sql += (
            "  AND (meta->>'finished_at')::timestamptz "
            "    > now() - (%s || ' days')::interval "
        )
        params = (window_days,)
    sql += "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3"
    return conn.execute(
        sql,
        params,
    ).fetchall()
