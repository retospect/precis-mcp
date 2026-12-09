"""Job-row history factory SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from psycopg import Connection, Cursor


def ended_lane_jobs(
    conn: Connection | Cursor, *, ended_statuses: Sequence[str], limit: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_id, lane, target_node, status, meta. Reads meta keys: lane, params, target_node, job_type. Also reads ref_tags, refs, tags.

    Decides: lane breaker counts ended jobs per lane, from finished jobs; on an empty table: every breaker closed
    """
    return conn.execute(
        """
            SELECT r.ref_id, r.parent_id, r.meta->>'lane',
                   r.meta->'params'->>'target_node', s.value, r.meta
              FROM refs r
              JOIN ref_tags st ON st.ref_id = r.ref_id
              JOIN tags s ON s.tag_id = st.tag_id
                         AND s.namespace = 'STATUS' AND s.value = ANY(%s)
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'run_slice'
               AND r.meta ? 'lane'
             ORDER BY r.ref_id DESC
             LIMIT %s
            """,
        (ended_statuses, limit),
    ).fetchall()


def lane_backoffs(conn: Connection | Cursor, *, job_type: str) -> list[tuple[Any, ...]]:
    """Return lane, host_refusal.until. Reads meta keys: lane, host_refusal, until, job_type. Also reads refs.

    Decides: newest host backoff per lane, from finished jobs; on an empty table: none
    """
    return conn.execute(
        """
            SELECT DISTINCT ON (r.meta->>'lane')
                   r.meta->>'lane', r.meta->'host_refusal'->>'until'
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'job_type' = %s
               AND r.meta ? 'lane'
             ORDER BY r.meta->>'lane', r.ref_id DESC
            """,
        (job_type,),
    ).fetchall()


def pass_rate_table(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return task_kind, n, gate_passed, and a ``{outcome: count}`` object
    per task kind — every stored outcome value, so the caller's vocabulary
    (``plans.outcome.HISTOGRAM_BUCKET``) decides the columns and a new
    outcome cannot fall out of the query. Reads meta keys: task_kind, outcome, gate_pass, job_type. Also reads refs."""
    return conn.execute(
        """
        WITH per AS (
            SELECT meta->>'task_kind' AS kind,
                   coalesce(meta->'outcome'->>'outcome', '') AS outcome,
                   count(*) AS n,
                   count(*) FILTER (
                       WHERE (meta->'outcome'->>'gate_pass')::boolean) AS passed
              FROM refs
             WHERE kind = 'job' AND retired_at IS NULL
               AND meta->>'job_type' = 'run_slice'
               AND meta ? 'outcome'
             GROUP BY 1, 2
        )
        SELECT kind,
               sum(n)::bigint AS n,
               sum(passed)::bigint AS gate_passed,
               jsonb_object_agg(outcome, n) AS outcomes
          FROM per
         GROUP BY 1 ORDER BY 2 DESC
        """
    ).fetchall()


def gate_lied_rate(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return task_kind, judged, lied. Reads meta keys: task_kind, outcome, gate_pass, verdict, job_type. Also reads refs."""
    return conn.execute(
        """
        SELECT meta->>'task_kind' AS kind,
               count(*) FILTER (WHERE meta ? 'verdict') AS judged,
               count(*) FILTER (
                   WHERE (meta->'outcome'->>'gate_pass')::boolean
                     AND meta->'verdict'->>'verdict' = 'fail') AS lied
          FROM refs
         WHERE kind = 'job' AND retired_at IS NULL
           AND meta->>'job_type' = 'run_slice'
           AND meta ? 'outcome'
           AND meta ? 'verdict'
         GROUP BY 1 ORDER BY 2 DESC
        """
    ).fetchall()


def ci_rerun_fired(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return one when a rerun exists. Reads meta keys: idem_key. Also reads refs.

    Decides: whether a CI rerun was fired for a key, from finished jobs; on an empty table: may fire once more
    """
    return conn.execute(
        """
            SELECT 1 FROM refs
             WHERE kind = 'job' AND retired_at IS NULL
               AND meta ->> 'idem_key' = %s
             LIMIT 1
            """,
        (idem_key,),
    ).fetchone()


def diagnosis_keys(
    conn: Connection | Cursor, *, idem_keys: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return idem_key. Reads meta keys: idem_key. Also reads refs.

    Decides: keys of diagnoses already minted, from finished jobs; on an empty table: minted again once
    """
    return conn.execute(
        "SELECT meta->>'idem_key' FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'idem_key' = ANY(%s)",
        (idem_keys,),
    ).fetchall()


def diagnosis_key_exists(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return one when a diagnosis exists. Reads meta keys: idem_key. Also reads refs.

    Decides: whether a diagnosis was already minted for this key, from finished jobs; on an empty table: minted again once
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'idem_key' = %s LIMIT 1",
        (idem_key,),
    ).fetchone()


def queue_moved_at(
    conn: Connection | Cursor, *, job_type: str, executor: str
) -> tuple[Any, ...] | None:
    """Return max claim timestamp. Reads meta keys: last_claimed_at, job_type, executor, started_at, at, reclaims. Also reads refs.

    Decides: when the queue last moved, from finished jobs; on an empty table: no time
    """
    return conn.execute(
        """
            SELECT max(ts) FROM (
                SELECT precis_try_timestamptz(r.meta->>'last_claimed_at') AS ts
                  FROM refs r
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = %s
                   AND r.meta->>'executor' = %s
                UNION ALL
                SELECT precis_try_timestamptz(r.meta->>'started_at') AS ts
                  FROM refs r
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = %s
                   AND r.meta->>'executor' = %s
                UNION ALL
                SELECT precis_try_timestamptz(rc.elem->>'at')
                  FROM refs r
                  JOIN LATERAL jsonb_array_elements(
                         COALESCE(r.meta->'reclaims', '[]'::jsonb)
                       ) AS rc(elem) ON TRUE
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = %s
                   AND r.meta->>'executor' = %s
            ) claims
            """,
        (job_type, executor, job_type, executor, job_type, executor),
    ).fetchone()


def tick_beats(
    conn: Connection | Cursor,
    *,
    now: datetime,
    handler_names: Sequence[str],
    pass_names: Sequence[str],
    count_keys: Sequence[str],
    since: datetime,
) -> list[tuple[Any, ...]]:
    """Return beat ts. Reads meta keys: job_type, plan_dispatch.dry_run,
    plan_dispatch.skipped. Also reads ref_tags, refs, tags and worker_logs
    (payload handler, report_only, skipped, error, error_class and count_keys).

    Decides: time since the last succeeded tick, from finished jobs; on an empty table: no beat on record
    """
    return conn.execute(
        """
            WITH beats AS NOT MATERIALIZED (
                SELECT rt.created_at AS ts
                  FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'job_type' = 'plan_dispatch'
                   AND r.meta->'plan_dispatch'->>'dry_run' = 'false'
                   AND NOT (r.meta->'plan_dispatch' ? 'skipped')
                   AND t.namespace = 'STATUS' AND t.value = 'succeeded'
                   AND rt.created_at <= %s
                UNION ALL
                SELECT ts FROM worker_logs
                 WHERE ((payload ? 'handler'
                         AND payload->>'handler' = ANY(%s))
                        OR pass = ANY(%s))
                   AND payload ?& %s::text[]
                   AND payload->>'report_only' = 'false'
                   AND NOT (payload ? 'skipped')
                   AND NOT (payload ? 'error')
                   AND NOT (payload ? 'error_class')
                   AND ts <= %s
            )
            SELECT ts FROM beats WHERE ts > %s
            UNION ALL
            SELECT max(ts) FROM beats WHERE ts <= %s
            ORDER BY ts
            """,
        (now, handler_names, pass_names, count_keys, now, since, since),
    ).fetchall()


def last_dispatch_success(conn: Connection | Cursor) -> tuple[Any, ...] | None:
    """Return max successful status created_at. Reads meta keys: job_type. Also reads ref_tags, refs, tags.

    Decides: newest succeeded tick, from finished jobs; on an empty table: none
    """
    return conn.execute(
        """
            SELECT max(rt.created_at)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'plan_dispatch'
               AND t.namespace = 'STATUS' AND t.value = 'succeeded'
            """
    ).fetchone()


def recent_pin_bump_jobs(
    conn: Connection | Cursor, *, job_type: str, limit: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, params.todo_id. Reads meta keys: params, todo_id, job_type. Also reads refs.

    Decides: todos a pin bump was made for, from finished jobs; on an empty table: none
    """
    return conn.execute(
        """
            SELECT j.ref_id, j.meta -> 'params' ->> 'todo_id' FROM refs j
             WHERE j.kind = 'job' AND j.retired_at IS NULL
               AND j.meta ->> 'job_type' = %s
             ORDER BY j.ref_id DESC
             LIMIT %s
            """,
        (job_type, limit),
    ).fetchall()


def landed_jobs(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return ref_id, meta (including landed_sha). Reads meta keys: job_type, landed_sha. Also reads refs."""
    return conn.execute(
        """
            SELECT ref_id, meta FROM refs
             WHERE kind = 'job' AND retired_at IS NULL
               AND meta->>'job_type' = 'land_slice'
               AND meta->>'landed_sha' IS NOT NULL
             ORDER BY ref_id
            """
    ).fetchall()


def latest_review_job_id(
    conn: Connection | Cursor, *, parent_id: int
) -> tuple[Any, ...] | None:
    """Return max ref_id. Reads meta keys: none. Also reads refs.

    Decides: highest job number under the todo, written to `rearmed_after_job`, from finished jobs; on an empty table: null
    """
    return conn.execute(
        "SELECT max(ref_id) FROM refs WHERE kind = 'job' AND parent_id = %s",
        (parent_id,),
    ).fetchone()


def quality_review_candidates(
    conn: Connection | Cursor, *, limit: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads meta keys: job_type, outcome, review, sampled, minted, judges, job, params, todo_id. Also reads refs."""
    return conn.execute(
        """
        SELECT r.ref_id, r.meta
          FROM refs r
         WHERE r.kind = 'job' AND r.retired_at IS NULL
           AND r.meta->>'job_type' = 'run_slice'
           AND (r.meta->'outcome'->'review'->>'sampled')::boolean
           AND NOT COALESCE(
                   (r.meta->'outcome'->'review'->>'minted')::boolean, false)
           AND NOT EXISTS (
                 SELECT 1 FROM refs j
                  WHERE j.kind = 'todo' AND j.retired_at IS NULL
                    AND (j.meta->'judges'->>'job')::bigint = r.ref_id)
           AND NOT EXISTS (
                 SELECT 1 FROM refs t
                  WHERE t.ref_id = (r.meta->'params'->>'todo_id')::bigint
                    AND t.meta ? 'judges')
         ORDER BY r.ref_id
         LIMIT %s
        """,
        (limit,),
    ).fetchall()


def transcript_audit_candidates(
    conn: Connection | Cursor, *, since: datetime, until: datetime, percent: int
) -> list[tuple[Any, ...]]:
    """Return todo ref_id. Reads meta keys: job_type. Also reads links, ref_tags, refs, tags."""
    return conn.execute(
        """
        WITH RECURSIVE roots AS (
            SELECT DISTINCT substring(t.value from 6)::bigint AS root_id
              FROM ref_tags rt JOIN tags t USING (tag_id)
              JOIN refs r ON r.ref_id = rt.ref_id
             WHERE t.namespace = 'OPEN' AND t.value LIKE 'plan:%%'
               AND substring(t.value from 6) ~ '^[0-9]+$'
               AND r.kind = 'todo' AND r.retired_at IS NULL
        ), tree AS (
            SELECT r.root_id, r.root_id AS todo_id FROM roots r
            UNION
            SELECT t.root_id, c.ref_id FROM tree t
              JOIN refs c ON c.parent_id = t.todo_id AND c.kind = 'todo'
        )
        SELECT r.ref_id FROM roots p JOIN refs r ON r.ref_id = p.root_id
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND r.updated_at >= %s AND r.updated_at <= %s
           AND mod(r.ref_id, 100) < %s
           AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags s USING (tag_id)
                        WHERE rt.ref_id = r.ref_id AND s.namespace = 'STATUS'
                          AND s.value IN ('done', 'won''t-do'))
           AND EXISTS (SELECT 1 FROM tree t JOIN refs j ON j.parent_id = t.todo_id
                        WHERE t.root_id = r.ref_id AND j.kind = 'job'
                          AND j.meta->>'job_type' IN ('run_slice', 'land_slice'))
           AND NOT EXISTS (
               SELECT 1 FROM links l JOIN refs a ON a.ref_id = l.src_ref_id
               JOIN ref_tags at ON at.ref_id = a.ref_id
               JOIN tags s ON s.tag_id = at.tag_id
                WHERE l.dst_ref_id = r.ref_id AND l.relation = 'related-to'
                  AND a.kind = 'todo' AND s.namespace = 'OPEN'
                  AND s.value = 'audit:transcript')
         ORDER BY r.updated_at, r.ref_id
        """,
        (since, until, percent),
    ).fetchall()


def transcript_audit_jobs(
    conn: Connection | Cursor, *, root_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta, status. Reads meta keys: job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
        WITH RECURSIVE tree AS (
            SELECT ref_id FROM refs WHERE ref_id = %s
            UNION
            SELECT c.ref_id FROM refs c JOIN tree t ON c.parent_id = t.ref_id
             WHERE c.kind = 'todo'
        )
        SELECT j.ref_id, j.meta,
               (SELECT s.value FROM ref_tags rt JOIN tags s USING (tag_id)
                 WHERE rt.ref_id = j.ref_id AND s.namespace = 'STATUS' LIMIT 1)
          FROM refs j JOIN tree t ON j.parent_id = t.ref_id
         WHERE j.kind = 'job' AND j.meta->>'job_type' IN ('run_slice', 'land_slice')
         ORDER BY j.created_at, j.ref_id
        """,
        (root_id,),
    ).fetchall()


_CATEGORY_BASE = (
    "  FROM refs\n"
    " WHERE kind = 'job' AND retired_at IS NULL\n"
    "   AND meta->>'job_type' = 'run_slice'\n"
    "   AND meta->>'task_kind' = %s\n"
    "   AND meta ? 'outcome'\n"
    "   AND ref_id <> %s\n"
)


def category_positive_decile(
    conn: Connection | Cursor, *, task_kind: str, exclude_job_id: int, field: str
) -> tuple[Any, ...] | None:
    """Return positive outcome decile. Reads meta keys: job_type, task_kind,
    outcome and outcome[field] (cost_usd or wall_s). Also reads refs.

    Decides: prior per task kind from old outcomes, from finished jobs; on an empty table: no prior
    """
    return conn.execute(
        "SELECT percentile_cont(0.1) WITHIN GROUP (\n"
        f"        ORDER BY (meta->'outcome'->>'{field}')::float)\n"
        + _CATEGORY_BASE
        + f"   AND (meta->'outcome'->>'{field}')::float > 0\n",
        (task_kind, exclude_job_id),
    ).fetchone()


def category_count(
    conn: Connection | Cursor, *, task_kind: str, exclude_job_id: int
) -> tuple[Any, ...]:
    """Return count. Reads meta keys: job_type, task_kind, outcome. Also reads refs.

    Decides: prior per task kind from old outcomes, from finished jobs; on an empty table: no prior
    """
    return cast(
        tuple[Any, ...],
        conn.execute(
            "SELECT count(*)\n" + _CATEGORY_BASE,
            (task_kind, exclude_job_id),
        ).fetchone(),
    )


def unrecorded_verdict_jobs(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return judge todo ref_id, judged job id. Reads todo meta judges.job and
    job meta verdict. Also reads todo refs.

    Decides: which judge verdicts still need recording, from finished jobs; on an empty table: all judge todos with job ids pass the missing-verdict check
    """
    return conn.execute(
        """
            SELECT t.ref_id,
                   (t.meta->'judges'->>'job')::bigint AS job_id
              FROM refs t
             WHERE t.kind = 'todo' AND t.retired_at IS NULL
               AND t.meta ? 'judges'
               AND NOT EXISTS (
                     SELECT 1 FROM refs j
                      WHERE j.ref_id = (t.meta->'judges'->>'job')::bigint
                        AND j.meta ? 'verdict')
            """
    ).fetchall()
