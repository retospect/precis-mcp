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


def cad_prior_turns(
    conn: Connection | Cursor, *, cad_id: int, exclude_job_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, result, instruction. Reads meta job_type and params.cad_ref_id/instruction; also reads chunks.

    After the migration: `cad.turn` records under the CAD part
    """
    return conn.execute(
        """
        SELECT r.ref_id,
               (SELECT c.text FROM chunks c
                 WHERE c.ref_id = r.ref_id AND c.chunk_kind = 'job_result'
                 ORDER BY c.ord DESC LIMIT 1)                                  AS result,
               r.meta->'params'->>'instruction'                               AS instruction
          FROM refs r
         WHERE r.kind = 'job'
           AND r.meta->>'job_type' = 'cad_discuss'
           AND (r.meta->'params'->>'cad_ref_id')::int = %s
           AND r.ref_id <> %s
           AND r.retired_at IS NULL
         ORDER BY r.ref_id ASC
    """,
        (cad_id, exclude_job_id),
    ).fetchall()


def pourbaix_cached_entries(
    conn: Connection | Cursor, *, cache_meta_key: str, cache_key: str
) -> list[tuple[Any, ...]]:
    """Return ref_id and cached entries. Reads meta job_type and the supplied cache meta/key.

    After the migration: state key `pathway.pourbaix.<chemsys>@<mp_version>`, with no record (note A)
    """
    return conn.execute(
        "SELECT ref_id, meta->%(meta)s->%(key)s FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = 'pourbaix_bulk' "
        "AND meta->%(meta)s ? %(key)s "
        "ORDER BY ref_id DESC LIMIT 20",
        {"meta": cache_meta_key, "key": cache_key},
    ).fetchall()


def fresh_autocatpath_jobs(
    conn: Connection | Cursor, *, structure_id: int, after_job_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id and meta. Reads meta job_type; returned meta supplies partial/results to harvest. Also reads child todo refs.

    After the migration: records `pathway.explore_result` under the candidate structure and `pathway.result` under the pathway; the watermark `quest_autocatpath_harvested_upto` on the structure becomes a state key holding a record id
    """
    return conn.execute(
        """
            SELECT j.ref_id, j.meta FROM refs j
             WHERE j.kind = 'job' AND j.retired_at IS NULL AND j.ref_id > %(upto)s
               AND (
                     (j.parent_id = %(sid)s
                      AND j.meta->>'job_type' = 'autocatpath_explore')
                  OR (j.meta->>'job_type' = 'autocatpath_aggregate'
                      AND j.parent_id IN (
                            SELECT ref_id FROM refs
                             WHERE parent_id = %(sid)s AND kind = 'todo'
                               AND retired_at IS NULL
                          ))
               )
             ORDER BY j.ref_id ASC
            """,
        {"sid": structure_id, "upto": after_job_id},
    ).fetchall()


def latest_relax_job(
    conn: Connection | Cursor, *, structure_id: int
) -> tuple[Any, ...] | None:
    """Return status and meta. Reads meta job_type; returned meta supplies struct_run_id and failure_reason to harvest. Also reads ref_tags and tags.

    After the migration: state key `structure.relax` on the structure: outcome of the newest relax run, written at finish; "is one running" stays a read of live runs
    """
    return conn.execute(
        "SELECT t.value, j.meta FROM refs j "
        "JOIN ref_tags rt ON rt.ref_id = j.ref_id "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE j.parent_id = %s AND j.kind = 'job' AND j.retired_at IS NULL "
        "AND j.meta->>'job_type' = 'struct_relax' AND t.namespace = 'STATUS' "
        "ORDER BY j.ref_id DESC LIMIT 1",
        (structure_id,),
    ).fetchone()


def latest_autocatpath_job(
    conn: Connection | Cursor, *, structure_id: int
) -> tuple[Any, ...] | None:
    """Return status and meta. Reads meta job_type; returned meta supplies pathway result and failure details. Also reads child todo refs, ref_tags and tags.

    After the migration: state key `pathway.run` on the candidate structure: outcome of the newest explore or aggregate run
    """
    return conn.execute(
        "SELECT t.value, j.meta FROM refs j "
        "JOIN ref_tags rt ON rt.ref_id = j.ref_id "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE j.kind = 'job' AND j.retired_at IS NULL "
        "AND t.namespace = 'STATUS' "
        "AND ((j.parent_id = %(sid)s "
        "      AND j.meta->>'job_type' = 'autocatpath_explore') "
        "  OR (j.meta->>'job_type' = 'autocatpath_aggregate' "
        "      AND j.parent_id IN ( "
        "            SELECT ref_id FROM refs "
        "             WHERE parent_id = %(sid)s AND kind = 'todo' "
        "               AND retired_at IS NULL "
        "          ))) "
        "ORDER BY j.ref_id DESC LIMIT 1",
        {"sid": structure_id},
    ).fetchone()


def pourbaix_scan_jobs(
    conn: Connection | Cursor, *, job_type: str, structure_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return sid, ref_id and meta. Reads meta job_type; returned meta supplies scan results. Also reads child todo refs.

    After the migration: record `structure.pourbaix_scan` under the structure
    """
    return conn.execute(
        "SELECT sid, ref_id, meta FROM ("
        "  SELECT sid, ref_id, meta,"
        "    row_number() OVER (PARTITION BY sid ORDER BY ref_id DESC) AS rn"
        "  FROM ("
        # reach jobs through parent_id (indexed) rather than scanning
        # every kind='job' ref and filtering on meta: that scan was
        # ~235 ms warm on prod (gr488208)
        "    SELECT j.parent_id AS sid, j.ref_id, j.meta FROM refs j"
        "    WHERE j.parent_id = ANY(%(sids)s) AND j.kind = 'job'"
        "      AND j.retired_at IS NULL AND j.meta->>'job_type' = %(jt)s"
        "    UNION ALL"
        "    SELECT t.parent_id, j.ref_id, j.meta FROM refs t"
        "    JOIN refs j ON j.parent_id = t.ref_id"
        "    WHERE t.parent_id = ANY(%(sids)s) AND t.kind = 'todo'"
        "      AND t.retired_at IS NULL AND j.kind = 'job'"
        "      AND j.retired_at IS NULL AND j.meta->>'job_type' = %(jt)s"
        "  ) u"
        ") q WHERE rn <= 100 ORDER BY sid, ref_id DESC",
        {"jt": job_type, "sids": structure_ids},
    ).fetchall()


def pathway_seed_partials(
    conn: Connection | Cursor, *, pathway_ref: str
) -> list[tuple[Any, ...]]:
    """Return ref_id and partial. Reads meta job_type, pathway_ref and partial.

    After the migration: `pathway.seed_result` under the pathway
    """
    return conn.execute(
        "SELECT ref_id, meta->'partial' FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = 'autocatpath_seed' "
        "AND meta->>'pathway_ref' = %(pw)s AND meta ? 'partial' "
        "ORDER BY ref_id",
        {"pw": pathway_ref},
    ).fetchall()


def garden_skip_streaks(
    conn: Connection | Cursor, *, job_type: str, exclude_job_id: int
) -> tuple[Any, ...] | None:
    """Return garden.detector_skip_streaks. Reads meta job_type and garden.detector_skip_streaks.

    After the migration: state key `garden.skip.<detector>`, one per detector, with no record (note A)
    """
    return conn.execute(
        "SELECT meta->'garden'->'detector_skip_streaks' FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = %s "
        "AND ref_id <> %s "
        "AND jsonb_typeof(meta->'garden'->'detector_skip_streaks') = 'object' "
        "ORDER BY ref_id DESC LIMIT 1",
        (job_type, exclude_job_id),
    ).fetchone()


def garden_saved_cursors(
    conn: Connection | Cursor, *, job_type: str
) -> tuple[Any, ...] | None:
    """Return garden.cursors. Reads meta job_type and garden.cursors.

    After the migration: state key `garden.cursor.<window>`, one per scan window, with no record (note A)
    """
    return conn.execute(
        "SELECT r.meta->'garden'->'cursors' FROM refs r "
        "WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "  AND r.meta->>'job_type' = %s "
        "  AND jsonb_typeof(r.meta->'garden'->'cursors') = 'object' "
        "ORDER BY r.ref_id DESC LIMIT 1",
        (job_type,),
    ).fetchone()


def accepted_measure_runs(
    conn: Connection | Cursor, *, run_tokens: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return tok and acc. Reads meta job_type, finished_at and acceptance.run_token; returns acceptance including papers, max_id, bar and z.

    After the migration: record `measure.acceptance` under the measure, one per judged run, found by `run_token`
    """
    return conn.execute(
        "SELECT j.meta -> 'acceptance' ->> 'run_token' AS tok, "
        "       j.meta -> 'acceptance' AS acc "
        "  FROM refs j "
        " WHERE j.kind = 'job' AND j.retired_at IS NULL "
        "   AND j.meta ->> 'job_type' = 'measure_accept' "
        "   AND j.meta ? 'finished_at' "
        "   AND j.meta -> 'acceptance' ->> 'run_token' = ANY(%s) "
        " ORDER BY j.meta ->> 'finished_at' DESC, j.ref_id DESC",
        (run_tokens,),
    ).fetchall()


def aggregate_seed_results(
    conn: Connection | Cursor, *, aggregate_todo_id: int
) -> list[tuple[Any, ...]]:
    """Return meta. Reads meta job_type; returned meta supplies seed partials. Also reads seed todo refs, ref_tags and tags.

    After the migration: record `pathway.seed_result`, one per seed, under the pathway; data: the partial, the seed's parameters, the seed todo
    """
    return conn.execute(
        """
            SELECT j.meta FROM refs t
              JOIN refs j ON j.parent_id = t.ref_id AND j.kind = 'job'
                          AND j.retired_at IS NULL
             WHERE t.parent_id = %s AND t.kind = 'todo' AND t.retired_at IS NULL
               AND j.meta->>'job_type' = 'autocatpath_seed'
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags tg ON tg.tag_id = rt.tag_id
                      WHERE rt.ref_id = j.ref_id AND tg.namespace = 'STATUS'
                        AND tg.value = 'succeeded'
                   )
             ORDER BY j.ref_id ASC
            """,
        (aggregate_todo_id,),
    ).fetchall()


def archivable_seed_jobs(
    conn: Connection | Cursor, *, pathway_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id and meta. Reads meta job_type and params.pathway_ref_id; returned meta supplies seed evidence. Also reads ref_tags and tags.

    After the migration: the same `pathway.seed_result` records under the pathway; the export reads them and no run
    """
    return conn.execute(
        """
            SELECT j.ref_id, j.meta FROM refs j
             WHERE j.kind = 'job' AND j.retired_at IS NULL
               AND j.meta->>'job_type' = 'autocatpath_seed'
               AND (j.meta->'params'->>'pathway_ref_id')::bigint = %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                        AND t.value = 'succeeded'
                   )
             ORDER BY j.ref_id ASC
            """,
        (pathway_id,),
    ).fetchall()


def sibling_coverage_scans(
    conn: Connection | Cursor, *, job_type: str, anchor_key: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, model, coverage, engine_version and corrections. Reads meta job_type, anchor_key, model, coverage, engine_version and corrections.

    After the migration: record `pathway.coverage_scan` under the structure whose surface was scanned; data: `anchor_key`, `model`, `engine_version`, `corrections`, `coverage`; found by `anchor_key`
    """
    return conn.execute(
        "SELECT ref_id, meta->>'model', meta->'coverage', "
        "meta->>'engine_version', meta->'corrections' FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = %(jt)s "
        "AND meta->>'anchor_key' = %(key)s "
        "ORDER BY ref_id DESC LIMIT 50",
        {"jt": job_type, "key": anchor_key},
    ).fetchall()


def seed_jobs_with_geometry(
    conn: Connection | Cursor, *, pathway_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id and meta. Reads meta job_type, params.pathway_ref_id and structures; returned meta supplies seed geometry. Also reads ref_tags and tags.

    After the migration: `pathway.seed_result` under the pathway (its field `structures`)
    """
    return conn.execute(
        """
            SELECT j.ref_id, j.meta FROM refs j
             WHERE j.kind = 'job' AND j.retired_at IS NULL
               AND j.meta->>'job_type' = 'autocatpath_seed'
               AND (j.meta->'params'->>'pathway_ref_id')::bigint = %s
               AND j.meta->'structures' <> '{}'::jsonb
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                        AND t.value = 'succeeded'
                   )
             ORDER BY j.ref_id ASC
            """,
        (pathway_id,),
    ).fetchall()


def cad_discussion_thread(
    conn: Connection | Cursor, *, cad_id: int, limit: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, status, result, instruction and created_at. Reads meta job_type and params.cad_ref_id/instruction; also reads chunks, ref_tags and tags.

    After the migration: record `cad.turn` (instruction and answer) under the CAD part
    """
    return conn.execute(
        """
        SELECT r.ref_id,
               (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) AS status,
               (SELECT c.text FROM chunks c
                 WHERE c.ref_id = r.ref_id AND c.chunk_kind = 'job_result'
                 ORDER BY c.ord DESC LIMIT 1)                                  AS result,
               r.meta->'params'->>'instruction'                               AS instruction,
               r.created_at
          FROM refs r
         WHERE r.kind = 'job'
           AND r.meta->>'job_type' = 'cad_discuss'
           AND (r.meta->'params'->>'cad_ref_id')::int = %s
           AND r.retired_at IS NULL
         ORDER BY r.ref_id ASC
         LIMIT %s
    """,
        (cad_id, limit),
    ).fetchall()


def latest_structure_proposal(
    conn: Connection | Cursor, *, structure_id: int
) -> tuple[Any, ...] | None:
    """Return ref_id, status, result and created_at. Reads meta job_type and params.structure_ref_id; also reads chunks, ref_tags and tags.

    After the migration: record `structure.proposal` under the structure
    """
    return conn.execute(
        """
        SELECT r.ref_id,
               (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) AS status,
               (SELECT c.text FROM chunks c
                 WHERE c.ref_id = r.ref_id AND c.chunk_kind = 'job_result'
                 ORDER BY c.ord DESC LIMIT 1)                                  AS result,
               r.created_at
          FROM refs r
         WHERE r.kind = 'job'
           AND r.meta->>'job_type' = 'structure_propose'
           AND (r.meta->'params'->>'structure_ref_id')::int = %s
           AND r.retired_at IS NULL
         ORDER BY r.ref_id DESC LIMIT 1
    """,
        (structure_id,),
    ).fetchone()


#: Revision-intent sweep — every ``survey_extract`` job row carrying
#: either marker: an unconsumed ``meta.survey_revision_request`` (the
#: ``Done`` race) or a consumed-but-never-returned
#: ``coordinator_state.restart`` (a coordinator exception or a crash —
#: see :func:`_sweep_revision_requests`). STATUS is deliberately not
#: selected here: the loop re-reads it under each row's lock, which is
#: the only read that can't race that job's own transition.
def survey_revision_jobs(
    conn: Connection | Cursor, *, revision_key: str, job_type: str, request_key: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, req and restart. Reads the supplied revision meta keys,
    job_type and coordinator_state.restart.

    After the migration: state key `survey.revision` on the surveyed thing: the request and the restart mark, so the sweep finds them after the run ended
    """
    return conn.execute(
        """
SELECT j.ref_id, j.meta -> %s AS req,
       j.meta -> 'coordinator_state' -> 'restart' AS restart
  FROM refs j
 WHERE j.kind = 'job' AND j.retired_at IS NULL
   AND j.meta ->> 'job_type' = %s
   AND (j.meta ? %s OR j.meta -> 'coordinator_state' ? 'restart')
 ORDER BY j.ref_id
""",
        (revision_key, job_type, request_key),
    ).fetchall()


# Every ``cad_propose`` job for a design — STATUS + its proposal chunk +
# the originating instruction. Keyed on ``params.cad_ref_id`` (CAD is not on
# the compute lane yet), so the query never needs a captured job id.
# The trailing WHERE/ORDER clause is appended per call site.
_PROPOSAL_SELECT = """
    SELECT r.ref_id,
           (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) AS status,
           (SELECT c.text FROM chunks c
             WHERE c.ref_id = r.ref_id AND c.chunk_kind = 'job_result'
             ORDER BY c.ord DESC LIMIT 1)                                  AS result,
           r.created_at,
           r.meta->'params'->>'instruction'                               AS instruction
      FROM refs r
     WHERE r.kind = 'job'
       AND r.meta->>'job_type' = 'cad_propose'
       AND (r.meta->'params'->>'cad_ref_id')::int = %s
       AND r.retired_at IS NULL
"""


def recent_cad_proposals(
    conn: Connection | Cursor, *, cad_id: int, limit: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, status, result, created_at and instruction. Reads meta
    job_type and params.cad_ref_id/instruction; also reads chunks, ref_tags and tags.

    After the migration: record `cad.proposal` under the CAD part
    """
    sql = _PROPOSAL_SELECT + " ORDER BY r.ref_id DESC LIMIT %s"
    return conn.execute(sql, (cad_id, limit)).fetchall()


def cad_proposal_by_job(
    conn: Connection | Cursor, *, cad_id: int, job_id: int
) -> tuple[Any, ...] | None:
    """Return ref_id, status, result, created_at and instruction. Reads meta
    job_type and params.cad_ref_id/instruction; also reads chunks, ref_tags and tags.

    After the migration: record `cad.proposal` under the CAD part
    """
    sql = _PROPOSAL_SELECT + " AND r.ref_id = %s"
    return conn.execute(sql, (cad_id, job_id)).fetchone()


def pourbaix_scan_success_tags(
    conn: Connection | Cursor, *, job_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, namespace and value for succeeded scan jobs.
    Reads no meta keys; also reads ref_tags and tags.
    """
    return conn.execute(
        "SELECT rt.ref_id, t.namespace, t.value "
        "FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = ANY(%s) AND t.namespace = 'STATUS' "
        "AND t.value = 'succeeded'",
        (job_ids,),
    ).fetchall()


def orphan_read_mcp_pid(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return meta.read_mcp_pid for cleaning up an orphaned job's read server."""
    return conn.execute(
        "SELECT meta->>'read_mcp_pid' FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()


def lock_survey_revision(
    conn: Connection | Cursor, *, job_id: int, request_key: str
) -> tuple[Any, ...] | None:
    """Return one for a live row carrying survey_revision_request or
    coordinator_state.restart, under a SKIP LOCKED row lock. Reads the supplied
    request key and coordinator_state.restart.
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s AND retired_at IS NULL "
        "AND (meta ? %s OR meta -> 'coordinator_state' ? 'restart') "
        "FOR UPDATE SKIP LOCKED",
        (
            job_id,
            request_key,
        ),
    ).fetchone()


def child_job_notes(
    conn: Connection | Cursor, *, job_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, chunk_kind as kind and text for child job results, events and
    summaries, ordered by ref_id and ord. Reads no meta keys; also reads chunks.
    """
    return conn.execute(
        "SELECT ref_id, chunk_kind AS kind, text "
        "FROM chunks "
        "WHERE ref_id = ANY(%s) "
        "AND chunk_kind IN "
        "  ('job_result', 'job_event', 'job_summary') "
        "ORDER BY ref_id, ord",
        (job_ids,),
    ).fetchall()
