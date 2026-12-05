"""Job-row results SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg import Connection, Cursor


def halt_receipt(
    conn: Connection | Cursor, *, job_id: int, parent_id: int
) -> tuple[Any, ...] | None:
    """Return halt. Reads meta keys: halt.

    After the migration: state key `work.halt` on the todo holds the whole receipt, written in the transaction that halts the run (today the todo has a copy that points at the job)
    """
    return conn.execute(
        "SELECT meta->'halt' FROM refs WHERE ref_id = %s AND parent_id = %s "
        "AND kind = 'job' AND retired_at IS NULL",
        (job_id, parent_id),
    ).fetchone()


def infra_halts_since(
    conn: Connection | Cursor, *, since: datetime
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_id, halt.at. Reads meta keys: halt.at, halt.class.

    After the migration: rows in `core.event` on the todo (event `halt`, the class in the payload); the trip counts events in the window
    """
    return conn.execute(
        """
        SELECT ref_id, parent_id, meta->'halt'->>'at'
          FROM refs WHERE kind = 'job' AND retired_at IS NULL
           AND meta->'halt'->>'class' = 'infra'
           AND updated_at >= %s
        """,
        (since,),
    ).fetchall()


def infra_halt_watermark(conn: Connection | Cursor) -> tuple[Any, ...] | None:
    """Return max ref_id, coalesced to zero. Reads meta keys: halt.class.

    After the migration: state key `work.halt_watermark`, an event id, with no record (note A)
    """
    return conn.execute(
        "SELECT COALESCE(max(ref_id), 0) FROM refs WHERE kind = 'job' "
        "AND meta->'halt'->>'class' = 'infra'"
    ).fetchone()


def halt_probe_result(
    conn: Connection | Cursor, *, parent_id: int, after_job_id: int
) -> tuple[Any, ...] | None:
    """Return meta, status. Reads job_type; returned meta supplies halt,
    recovery_retry_blocked and resumed_reason to the caller.

    After the migration: state key `work.halt_probe` on the probed todo: run id and outcome, written when the probe finishes
    """
    return conn.execute(
        """
        SELECT r.meta, COALESCE((SELECT t.value FROM ref_tags rt
               JOIN tags t ON t.tag_id = rt.tag_id
               WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1), 'queued')
          FROM refs r WHERE r.parent_id = %s AND r.kind = 'job'
           AND r.retired_at IS NULL AND r.ref_id > %s
           AND r.meta->>'job_type' = 'plan_tick'
         ORDER BY r.ref_id LIMIT 1
        """,
        (parent_id, after_job_id),
    ).fetchone()


def halt_probe_available(
    conn: Connection | Cursor,
    *,
    parent_id: int,
    cohort_tag: str,
    child_parent_id: int,
    terminal_statuses: Sequence[str],
) -> tuple[Any, ...] | None:
    """Return one when a probe is allowed. Reads meta keys: none.

    After the migration: nothing: it reads tags and live runs
    """
    return conn.execute(
        """
        SELECT 1 WHERE NOT EXISTS (
            SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = %s AND t.namespace = 'OPEN' AND t.value <> %s
               AND (t.value = 'halt' OR t.value LIKE 'halt:%%'
                    OR t.value = 'ask-user' OR t.value LIKE 'ask-user:%%'
                    OR t.value LIKE 'waiting-for:%%' OR t.value LIKE 'child-failed:%%')
        ) AND NOT EXISTS (
            SELECT 1 FROM refs c JOIN ref_tags rt ON rt.ref_id = c.ref_id
             JOIN tags t ON t.tag_id = rt.tag_id
             WHERE c.parent_id = %s AND c.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND ((c.kind = 'job' AND t.value <> ALL(%s))
                    OR (c.kind = 'todo' AND t.value NOT IN ('done', 'won''t-do', 'auto-timeout')))
        )
        """,
        (parent_id, cohort_tag, child_parent_id, terminal_statuses),
    ).fetchone()


def halt_probe_meta(
    conn: Connection | Cursor, *, parent_id: int, after_job_id: int
) -> tuple[Any, ...] | None:
    """Return meta. Reads job_type; returned meta supplies recovery_retry_blocked.

    After the migration: `work.halt_probe` on the todo; "newest run under a thing" from the queue while the run exists
    """
    return conn.execute(
        "SELECT meta FROM refs WHERE kind = 'job' AND parent_id = %s "
        "AND ref_id > %s AND meta->>'job_type' = 'plan_tick' "
        "ORDER BY ref_id LIMIT 1",
        (parent_id, after_job_id),
    ).fetchone()


def latest_child_job_id(
    conn: Connection | Cursor, *, parent_id: int
) -> tuple[Any, ...] | None:
    """Return max ref_id, coalesced to zero. Reads meta keys: none.

    After the migration: `work.halt_probe` on the todo; "newest run under a thing" from the queue while the run exists
    """
    return conn.execute(
        "SELECT COALESCE(max(ref_id), 0) FROM refs WHERE parent_id = %s AND kind = 'job'",
        (parent_id,),
    ).fetchone()


def prior_attempt_audit(
    conn: Connection | Cursor, *, parent_id: int, first_job_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads job_type; returned meta supplies halt.retry_safe,
    recovery_retry_blocked and transcript to the caller.

    After the migration: rows in `core.event` on the todo, one per ended tick with its audit
    """
    return conn.execute(
        "SELECT ref_id, meta FROM refs WHERE parent_id = %s AND kind = 'job' "
        "AND retired_at IS NULL AND ref_id >= %s "
        "AND meta->>'job_type' = 'plan_tick' ORDER BY ref_id",
        (parent_id, first_job_id),
    ).fetchall()


def tick_after_halt(
    conn: Connection | Cursor, *, parent_id: int, after_job_id: int
) -> tuple[Any, ...] | None:
    """Return one when a newer tick exists. Reads meta keys: job_type.

    After the migration: `work.halt_probe` on the todo (was a tick minted after the halt)
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'job' AND parent_id = %s "
        "AND ref_id > %s AND meta->>'job_type' = 'plan_tick' LIMIT 1",
        (parent_id, after_job_id),
    ).fetchone()


def pathway_job_tree_state(
    conn: Connection | Cursor, *, pathway_id: str, wrongful_tags: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return is_root, todo_id, todo_status, job_id, job_status, job_wrongful, job_reason. Reads meta keys: params, pathway_ref_id, error. Also reads chunks, ref_tags, refs, tags.

    After the migration: state key `pathway.seeds` on the pathway: each seed todo as open, done or failed, with the id of its result record; live runs from the queue
    """
    return conn.execute(
        """
                WITH agg AS (
                  SELECT ref_id FROM refs
                   WHERE kind = 'todo' AND retired_at IS NULL
                     AND meta->'params'->>'pathway_ref_id' = %(pid)s
                ),
                tree AS (
                  SELECT ref_id, TRUE AS is_root FROM agg
                  UNION ALL
                  SELECT t.ref_id, FALSE FROM refs t JOIN agg a ON t.parent_id = a.ref_id
                   WHERE t.kind = 'todo' AND t.retired_at IS NULL
                )
                SELECT
                  tr.is_root,
                  tr.ref_id AS todo_id,
                  COALESCE(
                    (SELECT tg.value FROM ref_tags rt JOIN tags tg
                        ON tg.tag_id = rt.tag_id
                      WHERE rt.ref_id = tr.ref_id AND tg.namespace = 'STATUS'
                      LIMIT 1),
                    'open'
                  ) AS todo_status,
                  j.ref_id AS job_id,
                  (SELECT tg2.value FROM ref_tags rt2 JOIN tags tg2
                      ON tg2.tag_id = rt2.tag_id
                    WHERE rt2.ref_id = j.ref_id AND tg2.namespace = 'STATUS'
                    LIMIT 1) AS job_status,
                  EXISTS (
                    SELECT 1 FROM ref_tags rt3 JOIN tags tg3
                        ON tg3.tag_id = rt3.tag_id
                     WHERE rt3.ref_id = j.ref_id AND tg3.namespace = 'OPEN'
                       AND tg3.value = ANY(%(wrongful_tags)s)
                  ) AS job_wrongful,
                  COALESCE(
                    j.meta->>'error',
                    (SELECT c.text FROM chunks c
                      WHERE c.ref_id = j.ref_id AND c.chunk_kind = 'job_event'
                        AND c.retired_at IS NULL
                      ORDER BY c.ord DESC LIMIT 1)
                  ) AS job_reason
                  FROM tree tr
                  LEFT JOIN refs j
                    ON j.parent_id = tr.ref_id AND j.kind = 'job'
                       AND j.retired_at IS NULL
                """,
        {"pid": pathway_id, "wrongful_tags": wrongful_tags},
    ).fetchall()


def partial_pathway_seed_state(
    conn: Connection | Cursor, *, todo_id: int
) -> tuple[Any, ...] | None:
    """Return todo_status, n_jobs, dead_jobs. Reads meta keys: none. Also reads ref_tags, refs, tags.

    After the migration: the same `pathway.seeds` key and the `pathway.seed_result` records
    """
    return conn.execute(
        """
                SELECT COALESCE(
                         (SELECT t.value FROM ref_tags rt JOIN tags t
                             ON t.tag_id = rt.tag_id
                           WHERE rt.ref_id = %(t)s AND t.namespace = 'STATUS'
                           LIMIT 1),
                         'open') AS todo_status,
                       count(j.ref_id) AS n_jobs,
                       count(j.ref_id) FILTER (
                         WHERE COALESCE(
                                 (SELECT tj.value FROM ref_tags rj
                                     JOIN tags tj ON tj.tag_id = rj.tag_id
                                   WHERE rj.ref_id = j.ref_id
                                     AND tj.namespace = 'STATUS' LIMIT 1),
                                 'open')
                           IN ('failed', 'cancelled')
                       ) AS dead_jobs
                  FROM refs st
                  LEFT JOIN refs j ON j.parent_id = st.ref_id
                       AND j.kind = 'job' AND j.retired_at IS NULL
                 WHERE st.ref_id = %(t)s AND st.retired_at IS NULL
                 GROUP BY st.ref_id
                """,
        {"t": todo_id},
    ).fetchone()


def candidate_job_summary(
    conn: Connection | Cursor,
    *,
    candidate_ids: Sequence[int],
    inspect_relax_ids: Sequence[int],
) -> list[tuple[Any, ...]]:
    """Return candidate_id, job_type, status, attempts, ref_id, finished_at, status_at, struct_run_id, run id, converged, energy exists. Reads meta keys: job_type, finished_at, struct_run_id. Also reads ref_tags, refs, struct_runs, tags.

    After the migration: reads the result records and the keys `structure.relax` and `pathway.run` of each candidate; no run
    """
    return conn.execute(
        """
            WITH barrier_tree AS (
                SELECT DISTINCT ON (parent_id) parent_id AS candidate_id, ref_id
                FROM refs
                WHERE parent_id = ANY(%(ids)s) AND kind = 'todo'
                  AND retired_at IS NULL AND meta->>'job_type' = 'autocatpath_aggregate'
                ORDER BY parent_id, ref_id DESC
            ), job_parents AS (
                SELECT sid AS candidate_id, sid AS parent_id, 'struct_relax' AS job_type
                FROM unnest(%(ids)s::bigint[]) AS ids(sid)
                UNION ALL
                SELECT sid, sid, 'autocatpath_explore'
                FROM unnest(%(ids)s::bigint[]) AS ids(sid)
                WHERE NOT EXISTS (SELECT 1 FROM barrier_tree WHERE candidate_id = sid)
                UNION ALL
                SELECT candidate_id, ref_id, 'autocatpath_aggregate' FROM barrier_tree
                UNION ALL
                SELECT tree.candidate_id, seed.ref_id, 'autocatpath_seed'
                FROM barrier_tree tree
                JOIN refs seed ON seed.parent_id = tree.ref_id
                WHERE seed.kind = 'todo' AND seed.retired_at IS NULL
            ), latest_jobs AS (
                SELECT DISTINCT ON (p.parent_id, p.job_type)
                       p.candidate_id, p.job_type, t.value AS status,
                       CASE WHEN p.job_type = 'struct_relax' AND t.value = 'succeeded'
                                  AND p.candidate_id = ANY(%(inspect_relax)s)
                            THEN j.ref_id END AS relax_job_id,
                       rt.created_at AS status_at
                FROM job_parents p
                JOIN refs j ON j.parent_id = p.parent_id AND j.meta->>'job_type' = p.job_type
                JOIN ref_tags rt ON rt.ref_id = j.ref_id
                JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
                WHERE j.kind = 'job' AND j.retired_at IS NULL
                ORDER BY p.parent_id, p.job_type, j.ref_id DESC,
                         rt.created_at DESC, rt.tag_id DESC
            ), grouped_jobs AS (
                SELECT candidate_id, job_type, status, count(*) AS attempts,
                       max(relax_job_id) AS relax_job_id, max(status_at) AS status_at
                FROM latest_jobs
                GROUP BY candidate_id, job_type, status
            )
            SELECT l.candidate_id, l.job_type, l.status, l.attempts, j.ref_id,
                   j.meta->>'finished_at', l.status_at,
                   j.meta->>'struct_run_id', r.id, r.converged, r.energy IS NOT NULL
            FROM grouped_jobs l
            LEFT JOIN refs j ON j.ref_id = l.relax_job_id
            LEFT JOIN struct_runs r ON r.ref_id = l.candidate_id
                AND to_jsonb(r.id) = j.meta->'struct_run_id'
            ORDER BY l.candidate_id, l.job_type, l.status
            """,
        {"ids": candidate_ids, "inspect_relax": inspect_relax_ids},
    ).fetchall()


def latest_succeeded_diagnosis(
    conn: Connection | Cursor, *, gripe_id: int
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta keys: job_type, params, gripe_id. Also reads ref_tags, refs, tags.

    After the migration: record `gripe.diagnosis` under the gripe
    """
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta ->> 'job_type' = 'diagnose_gripe'
               AND (r.meta -> 'params' ->> 'gripe_id')::bigint = %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t
                       ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS' AND t.value = 'succeeded'
                   )
             ORDER BY r.ref_id DESC
             LIMIT 1
            """,
        (gripe_id,),
    ).fetchone()


def launched_since_handback(
    conn: Connection | Cursor, *, todo_id: int, since: datetime, launch_prefix: str
) -> tuple[Any, ...] | None:
    """Return one when a build launched after the handback. Reads meta keys: job_type, interrupted_build. Also reads chunks, refs.

    After the migration: record `factory.handback` under the slice todo, written when the review finishes
    """
    return conn.execute(
        """
            SELECT 1
              FROM refs r JOIN chunks c USING (ref_id)
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'run_slice' AND r.parent_id = %s
               AND r.meta->>'interrupted_build' IS DISTINCT FROM 'true'
               AND c.chunk_kind = 'job_event' AND c.created_at >= %s
               AND starts_with(c.text, %s)
             LIMIT 1
            """,
        (todo_id, since, launch_prefix),
    ).fetchone()
