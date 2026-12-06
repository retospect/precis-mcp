"""Job-row history outside SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg import Connection, Cursor


def recent_garden_runs(
    conn: Connection | Cursor, *, job_type: str, limit: int
) -> list[tuple[Any, ...]]:
    """Return created_at, status, proposals and skipped. Reads meta job_type and garden.proposals/skipped; also reads ref_tags and tags.

    Decides: cooling by the streak of dry runs, from finished jobs; on an empty table: not cooled, the garden runs
    """
    return conn.execute(
        "SELECT r.created_at, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) "
        "    AS status, "
        "  COALESCE((r.meta->'garden'->>'proposals')::int, 0) AS proposals, "
        "  r.meta->'garden'->>'skipped' AS skipped "
        "FROM refs r "
        "WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "  AND r.meta->>'job_type' = %s "
        "ORDER BY r.ref_id DESC LIMIT %s",
        (job_type, limit),
    ).fetchall()


def slice_decision_rollup(
    conn: Connection | Cursor, *, window_days: int
) -> list[tuple[Any, ...]]:
    """Return task_class, count, agree count and lane_match count. Reads meta job_type and decision.task_class/agree/lane_match."""
    return conn.execute(
        "SELECT COALESCE(meta->'decision'->>'task_class', 'unknown'), count(*), "
        "count(*) FILTER (WHERE meta->'decision'->>'agree' = 'true'), "
        "count(*) FILTER (WHERE meta->'decision'->>'lane_match' = 'true') "
        "FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'job_type' = 'run_slice' AND meta ? 'decision' "
        "AND created_at > now() - (%s * interval '1 day') "
        "GROUP BY 1 ORDER BY count(*) DESC, 1",
        (window_days,),
    ).fetchall()


def last_succeeded_secret_job(
    conn: Connection | Cursor, *, job_types: Sequence[str]
) -> tuple[Any, ...] | None:
    """Return ref_id and updated_at. Reads meta job_type; also reads ref_tags and tags.

    Decides: when the secret check last succeeded, from finished jobs; on an empty table: never
    """
    return conn.execute(
        """
            SELECT r.ref_id, r.updated_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = ANY(%s)
               AND t.namespace = 'STATUS' AND t.value = 'succeeded'
             ORDER BY r.updated_at DESC
             LIMIT 1
            """,
        (job_types,),
    ).fetchone()


def anchored_todos(
    conn: Connection | Cursor,
    *,
    anchors: Sequence[str],
    decimal_anchors: Sequence[str],
    anchor_join_sql: str,
    anchor_match_sql: str,
) -> list[tuple[Any, ...]]:
    """Return todo ref_id, title, anchor, request_sha, status, started, asking, failed_tag, audit, created_at and decimal_anchor. Reads todo meta anchor/request_sha and supplied anchor predicates; no job meta keys. Also reads todo refs, ref_tags and tags."""
    return conn.execute(
        "SELECT r.ref_id, r.title, r.meta->>'anchor' AS anchor, "
        "  r.meta->>'request_sha' AS request_sha, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) AS status, "
        "  EXISTS (SELECT 1 FROM refs j WHERE j.parent_id = r.ref_id "
        "          AND j.kind = 'job') AS started, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN' "
        "      AND t.value LIKE 'ask-user:%%' LIMIT 1) AS asking, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN' "
        "      AND t.value LIKE 'child-failed:%%' LIMIT 1) AS failed_tag, "
        # AUDIT:<category> — a content-QA audit stamps this on the anchored
        # change-request todo so the reader badges the chunk by category.
        "  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'AUDIT' LIMIT 1) AS audit, "
        "  r.created_at, a.decimal_anchor "
        "FROM refs r "
        + anchor_join_sql
        + "WHERE r.kind = 'todo' AND r.retired_at IS NULL AND "
        + anchor_match_sql,
        (anchors, decimal_anchors),
    ).fetchall()


def draft_attached_work(
    conn: Connection | Cursor, *, draft_id: int, limit: int
) -> list[tuple[Any, ...]]:
    """Return todo ref_id, title, blocked, jobs and ask_tags. Reads no meta keys; also reads project and todo refs, links, ref_tags and tags."""
    return conn.execute(
        """
                WITH RECURSIVE proj AS (
                    SELECT l.dst_ref_id AS pid FROM links l
                      JOIN refs o ON o.ref_id = l.dst_ref_id
                                 AND o.retired_at IS NULL
                     WHERE l.src_ref_id = %(draft)s AND l.relation = 'draft-of'
                     ORDER BY l.dst_ref_id LIMIT 1
                ),
                subtree AS (
                    SELECT r.ref_id FROM refs r JOIN proj ON r.ref_id = proj.pid
                    UNION ALL
                    SELECT c.ref_id FROM refs c
                      JOIN subtree s ON c.parent_id = s.ref_id
                     WHERE c.kind = 'todo' AND c.retired_at IS NULL
                ),
                open_todos AS (
                    SELECT r.ref_id, r.title
                      FROM refs r
                      JOIN subtree s ON s.ref_id = r.ref_id
                      JOIN ref_tags rt ON rt.ref_id = r.ref_id
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE r.kind = 'todo' AND r.retired_at IS NULL
                       AND t.namespace = 'STATUS' AND t.value = 'open'
                ),
                bubbles AS (
                    SELECT rt.ref_id, count(*) AS n
                      FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE t.namespace = 'OPEN' AND t.value LIKE 'child-failed:%%'
                     GROUP BY rt.ref_id
                ),
                jobs AS (
                    SELECT j.parent_id AS todo_id, j.ref_id AS job_id,
                           COALESCE(t.value, 'queued') AS status
                      FROM refs j
                      LEFT JOIN ref_tags rt ON rt.ref_id = j.ref_id
                      LEFT JOIN tags t
                        ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
                     WHERE j.kind = 'job' AND j.retired_at IS NULL
                ),
                asks AS (
                    -- ``ask-user[:question]`` tags: work waiting on a human.
                    SELECT rt.ref_id,
                           array_agg(t.value ORDER BY t.value) AS ask_tags
                      FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE t.namespace = 'OPEN'
                       AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
                     GROUP BY rt.ref_id
                )
                SELECT o.ref_id, o.title,
                       (b.n IS NOT NULL) AS blocked,
                       COALESCE(
                           jsonb_agg(
                               jsonb_build_array(jb.job_id, jb.status)
                               ORDER BY jb.job_id
                           ) FILTER (WHERE jb.job_id IS NOT NULL),
                           '[]'::jsonb
                       ) AS jobs,
                       a.ask_tags
                  FROM open_todos o
                  LEFT JOIN bubbles b ON b.ref_id = o.ref_id
                  LEFT JOIN jobs jb ON jb.todo_id = o.ref_id
                  LEFT JOIN asks a ON a.ref_id = o.ref_id
                 GROUP BY o.ref_id, o.title, b.n, a.ask_tags
                HAVING b.n IS NOT NULL
                    OR a.ask_tags IS NOT NULL
                    OR bool_or(jb.status IN ('running', 'queued', 'failed'))
                 ORDER BY (b.n IS NOT NULL OR a.ask_tags IS NOT NULL) DESC,
                          o.ref_id
                 LIMIT %(limit)s
                """,
        {"draft": draft_id, "limit": limit},
    ).fetchall()


def datasheet_facts_count(
    conn: Connection | Cursor, *, job_type: str
) -> tuple[Any, ...] | None:
    """Return count. Reads meta job_type.

    Decides: daily cap, from finished jobs; on an empty table: counts from zero
    """
    return conn.execute(
        "SELECT count(*) FROM refs WHERE kind = 'job' "
        "AND meta->>'job_type' = %s "
        "AND created_at >= now() - interval '24 hours'",
        (job_type,),
    ).fetchone()


def succeeded_aggregate_job(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return ref_id. Reads meta idem_key; also reads ref_tags and tags.

    Decides: an aggregate that already succeeded is not run again, from finished jobs; on an empty table: run again
    """
    return conn.execute(
        """
                SELECT r.ref_id
                  FROM refs r
                 WHERE r.kind = 'job' AND r.retired_at IS NULL
                   AND r.meta->>'idem_key' = %s
                   AND EXISTS (
                         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                          WHERE rt.ref_id = r.ref_id
                            AND t.namespace = 'STATUS' AND t.value = 'succeeded')
                 ORDER BY r.ref_id DESC
                 LIMIT 1
                """,
        (idem_key,),
    ).fetchone()


def last_context_capture(
    conn: Connection | Cursor, *, job_type: str
) -> tuple[Any, ...] | None:
    """Return ref_id and meta. Reads meta job_type, assembled_context and assembled_context_at."""
    return conn.execute(
        """
            SELECT ref_id, meta
              FROM refs
             WHERE kind = 'job'
               AND retired_at IS NULL
               AND meta ? 'assembled_context'
               AND meta->>'job_type' = %s
             ORDER BY meta->>'assembled_context_at' DESC NULLS LAST
             LIMIT 1
            """,
        (job_type,),
    ).fetchone()


def queue_wait_by_class(
    conn: Connection | Cursor, *, window: str, host_params: Sequence[str], host_sql: str
) -> list[tuple[Any, ...]]:
    """Return cls, n, p50, p95 and wmax. Reads meta origin, started_at and the supplied host predicate. Host parameters retain the caller's fragment order."""
    return conn.execute(
        f"""
                SELECT COALESCE(j.meta->>'origin', 'unknown') AS cls,
                       count(*) AS n,
                       percentile_cont(0.5) WITHIN GROUP (ORDER BY w.wait_s) AS p50,
                       percentile_cont(0.95) WITHIN GROUP (ORDER BY w.wait_s) AS p95,
                       max(w.wait_s) AS wmax
                  FROM refs j
                  CROSS JOIN LATERAL (
                        SELECT EXTRACT(EPOCH FROM (
                                 (j.meta->>'started_at')::timestamptz - j.created_at
                               ))::float8 AS wait_s
                      ) w
                 WHERE j.kind = 'job' AND j.retired_at IS NULL
                   AND (j.meta->>'started_at') IS NOT NULL
                   AND j.created_at > now() - %s::interval
                   AND w.wait_s >= 0{host_sql}
                 GROUP BY 1
                """,
        (window, *host_params),
    ).fetchall()


def pathway_run_jobs(
    conn: Connection | Cursor, *, pathway_ref: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, job_type, seed, lease_host, wall_s, status and summary. Reads meta job_type, params.seed, lease_host, wall_s and pathway_ref; also reads chunks, ref_tags and tags."""
    return conn.execute(
        "SELECT ref_id, meta->>'job_type', meta->'params'->>'seed', "
        "meta->>'lease_host', meta->>'wall_s', "
        "(SELECT t.value FROM ref_tags rt JOIN tags t "
        "ON t.tag_id = rt.tag_id WHERE rt.ref_id = refs.ref_id "
        "AND t.namespace = 'STATUS' ORDER BY t.value LIMIT 1), "
        "(SELECT c.text FROM chunks c WHERE c.ref_id = refs.ref_id "
        "AND c.chunk_kind = 'job_summary' ORDER BY c.ord DESC LIMIT 1) "
        "FROM refs "
        "WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'pathway_ref' = %s "
        "ORDER BY ref_id DESC LIMIT 10",
        (pathway_ref,),
    ).fetchall()


def structure_run_job(
    conn: Connection | Cursor, *, structure_id: int, run_id: str
) -> tuple[Any, ...] | None:
    """Return ref_id and status. Reads meta struct_run_id; also reads ref_tags and tags."""
    return conn.execute(
        "SELECT r.ref_id, "
        "       (SELECT t.value FROM ref_tags rt JOIN tags t "
        "          ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS' "
        "         WHERE rt.ref_id = r.ref_id LIMIT 1) "
        "  FROM refs r "
        " WHERE r.parent_id = %s AND r.kind = 'job' "
        "   AND r.retired_at IS NULL "
        "   AND r.meta->>'struct_run_id' = %s "
        " ORDER BY r.ref_id DESC LIMIT 1",
        (structure_id, run_id),
    ).fetchone()


def todo_child_jobs(
    conn: Connection | Cursor, *, todo_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, parent_id, title, lease_until, created_at and started_at. Reads meta lease_until and started_at."""
    return conn.execute(
        "SELECT ref_id, parent_id, title, meta->>'lease_until', "
        "created_at, meta->>'started_at' "
        "FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND parent_id = ANY(%s)",
        (todo_ids,),
    ).fetchall()


def latest_child_transcript(
    conn: Connection | Cursor, *, parent_id: int
) -> tuple[Any, ...] | None:
    """Return ref_id and transcript. Reads meta transcript."""
    return conn.execute(
        "SELECT ref_id, meta->>'transcript' FROM refs "
        "WHERE parent_id = %s AND kind = 'job' AND meta ? 'transcript' "
        "ORDER BY created_at DESC LIMIT 1",
        (parent_id,),
    ).fetchone()


#: The recorded job stamps: every ``release_cut`` job that reached its
#: stamp (``meta.release_cut``), oldest first — the r<N> history one
#: pass's re-cuts write — plus every ``ci_verdict_poll`` stamp, which is
#: the only record of the in-flight run's id while its verdict is still
#: out (a parked poll restamps it each wake). Scoped by ``parent_id``
#: (the dispatcher's ``_mint_job`` parents a job to the plan node it
#: serves — an indexed column, so the read stays off the whole jobs
#: table).
def release_pass_jobs(
    conn: Connection | Cursor, *, node_ids: Sequence[int]
) -> list[tuple[Any, ...]]:
    """Return ref_id, node_id, updated_at, cut and poll.
    Reads meta release_cut and ci_verdict_poll.
    """
    return conn.execute(
        """
SELECT r.ref_id, r.parent_id AS node_id, r.updated_at,
       r.meta -> 'release_cut' AS cut,
       r.meta -> 'ci_verdict_poll' AS poll
  FROM refs r
 WHERE r.kind = 'job' AND r.retired_at IS NULL
   AND r.parent_id = ANY(%s)
   AND (r.meta ? 'release_cut' OR r.meta ? 'ci_verdict_poll')
 ORDER BY r.ref_id
""",
        (node_ids,),
    ).fetchall()


def build_runs_sql(*, floor_slack: str) -> str:
    """Return the build-run projection and filters template. Reads job meta
    lane, model, adapter, task_kind, explore, outcome.gate_pass, attempt_free,
    params.todo_id, job_type and the supplied signal key; also reads todo refs
    and todo meta task_class.
    """
    return (
        "SELECT j.meta->>'lane', "
        "COALESCE(NULLIF(j.meta->>'model', ''), %s), "
        "j.meta->>'adapter', "
        "COALESCE(j.meta->>'task_kind', 'unknown'), "
        "COALESCE(t.meta->>'task_class', 'code'), "
        "(j.created_at AT TIME ZONE 'UTC')::date, "
        "COALESCE(j.meta->>'explore', '') = 'true', "
        "j.meta->(%s::text), "
        "j.meta->'outcome'->'gate_pass', "
        "j.meta->>'attempt_free' "
        "FROM refs j LEFT JOIN refs t ON t.kind = 'todo' AND t.ref_id = "
        "CASE WHEN j.meta->'params'->>'todo_id' ~ '^[0-9]{{1,18}}$' "
        "THEN (j.meta->'params'->>'todo_id')::bigint END "
        "WHERE j.ref_id > COALESCE((SELECT f.ref_id FROM refs f "
        "WHERE f.created_at <= now() - (%s * interval '1 day') "
        f"- interval '{floor_slack}' "
        "ORDER BY f.ref_id DESC LIMIT 1), 0) "
        "AND j.kind = 'job' AND j.retired_at IS NULL "
        "AND j.meta->>'job_type' = 'run_slice' "
        "AND j.created_at > now() - (%s * interval '1 day') "
        "AND j.meta ? 'lane' AND j.meta->>'adapter' IS NOT NULL "
        "AND COALESCE(t.meta->>'task_class', 'code') = 'code'"
        "{filters}"
    )


def build_runs(
    conn: Connection | Cursor, *, filters: str, params: Sequence[Any], floor_slack: str
) -> list[tuple[Any, ...]]:
    """Return lane, model, adapter, task_kind, task_class, UTC day, explored,
    signal, gate_pass and attempt_free. Reads the meta keys documented by
    build_runs_sql; also reads todo refs. Parameters retain the caller's
    variable filter order.

    Decides: model suitability per lane from build outcomes, from finished jobs; on an empty table: no evidence, defaults
    """
    return conn.execute(
        build_runs_sql(floor_slack=floor_slack).format(filters=filters), params
    ).fetchall()


def completion_columns(*, geometry_columns: str, run_columns: str) -> str:
    """The select list of :func:`structure_completion`, for a statement
    ``FROM refs r`` with the parameters run_fetch, request_fetch and
    selected_run_id.
    """
    return (
        geometry_columns
        + """,
 COALESCE((SELECT jsonb_agg(to_jsonb(run) ORDER BY run.created_at DESC, run.id DESC)::text
 FROM (SELECT """
        + run_columns
        + """ FROM struct_runs s WHERE s.ref_id=r.ref_id
 ORDER BY s.created_at DESC, s.id DESC LIMIT %(run_fetch)s) run), '[]') AS runs_json,
 (SELECT s.ref_id FROM struct_runs s WHERE s.id=%(selected_run_id)s) AS selected_owner,
 (SELECT to_jsonb(run)::text FROM (SELECT """
        + run_columns
        + """ FROM struct_runs s
 WHERE s.id=%(selected_run_id)s AND s.ref_id=r.ref_id) run) AS selected_json,
 COALESCE((SELECT jsonb_agg(to_jsonb(job) ORDER BY job.created_at DESC, job.ref_id DESC)::text
 FROM (SELECT j.ref_id, j.parent_id, j.created_at,
 j.meta->'struct_run_id' AS result_run_id,
 j.meta->>'failure_reason' AS failure_reason,
 (SELECT jsonb_agg(t.value ORDER BY t.value) FROM ref_tags rt JOIN tags t USING(tag_id)
 WHERE rt.ref_id=j.ref_id AND t.namespace='STATUS') AS statuses
 FROM refs j WHERE j.kind='job' AND j.retired_at IS NULL
 AND j.parent_id=r.ref_id AND j.meta->>'job_type'='struct_relax'
 AND j.meta->'params'->'structure_ref_id'=to_jsonb(r.ref_id)
 ORDER BY j.created_at DESC, j.ref_id DESC LIMIT %(request_fetch)s) job), '[]') AS requests_json
"""
    )


# Fixed SQL field projection: intentionally excludes POSCAR, order, forces,
# charges, frames and final_geometry. No per-run cache lookup loop.
def structure_completion(
    conn: Cursor[dict[str, Any]],
    *,
    structure_id: int,
    run_fetch: int,
    request_fetch: int,
    selected_run_id: int | None,
    geometry_columns: str,
    run_columns: str,
) -> dict[str, Any] | None:
    """Return ref_id, meta_json, atoms_json, bonds_json, runs_json,
    selected_owner, selected_json and requests_json on a dict-row cursor.
    Reads job meta struct_run_id, failure_reason, job_type and
    params.structure_ref_id, structure meta, and run params.completion.
    Also reads structure refs, struct_runs, struct_atoms, struct_bonds,
    ref_tags and tags via the supplied geometry and run projections.
    """
    columns = completion_columns(
        geometry_columns=geometry_columns, run_columns=run_columns
    )
    conn.execute(
        "SELECT "
        + columns
        + " FROM refs r WHERE r.ref_id=%(ref_id)s AND r.kind='structure' AND r.retired_at IS NULL",
        {
            "ref_id": structure_id,
            "run_fetch": run_fetch,
            "request_fetch": request_fetch,
            "selected_run_id": selected_run_id,
        },
    )
    return conn.fetchone()


def weekly_job_counts(
    conn: Connection | Cursor,
    *,
    common_sql: str,
    simulation_types: Sequence[str],
    since: datetime,
    until: datetime,
) -> list[tuple[Any, ...]]:
    """Return class, job_type, state and count. Reads meta job_type; also reads refs, ref_tags and tags through the supplied common CTE."""
    sql = """
        SELECT CASE WHEN meta->>'job_type' = ANY(%s) THEN 'simulation'
               ELSE 'infrastructure' END, meta->>'job_type', coalesce(state, 'unknown'), count(*)
        FROM live WHERE kind = 'job' AND created_at >= %s AND created_at < %s
        GROUP BY 1,2,3 ORDER BY 1,2,3
    """
    return conn.execute(common_sql + sql, (simulation_types, since, until)).fetchall()


def weekly_releases(
    conn: Connection | Cursor, *, common_sql: str, since: datetime, until: datetime
) -> list[tuple[Any, ...]]:
    """Return ref_id, event, release, sha and state_at. Reads meta job_type, release_cut.rN/sha and release_confirm.rN/sha; also reads refs, ref_tags and tags through the supplied common CTE."""
    sql = """
        SELECT ref_id, meta->>'job_type',
          coalesce(meta#>>'{release_cut,rN}', meta#>>'{release_confirm,rN}'),
          coalesce(meta#>>'{release_cut,sha}', meta#>>'{release_confirm,sha}'), state_at
        FROM live WHERE kind = 'job' AND meta->>'job_type' IN ('release_cut','release_confirm')
          AND state = 'succeeded' AND state_at >= %s AND state_at < %s
        ORDER BY state_at, ref_id
    """
    return conn.execute(common_sql + sql, (since, until)).fetchall()


def weekly_land_success(
    conn: Connection | Cursor, *, common_sql: str, since: datetime, until: datetime
) -> list[tuple[Any, ...]]:
    """Return succeeded count, terminal count and success percentage. Reads meta job_type; also reads refs, ref_tags and tags through the supplied common CTE."""
    sql = """
        SELECT count(*) FILTER (WHERE state = 'succeeded'), count(*),
          coalesce(round(100.0 * count(*) FILTER (WHERE state = 'succeeded')
            / nullif(count(*),0), 2), 0)
        FROM live WHERE kind = 'job' AND meta->>'job_type' = 'land_slice'
          AND state IN ('succeeded','failed','cancelled','timed-out')
          AND state_at >= %s AND state_at < %s
    """
    return conn.execute(common_sql + sql, (since, until)).fetchall()


def weekly_active_quests(
    conn: Connection | Cursor,
    *,
    common_sql: str,
    tick_since: datetime,
    tick_until: datetime,
    simulation_types: Sequence[str],
    simulation_since: datetime,
    simulation_until: datetime,
) -> list[tuple[Any, ...]]:
    """Return quest ref_id, tick count and simulation count. Reads meta job_type and params.quest_id; also reads quest refs, chunks, links, ref_tags and tags through the supplied common CTE."""
    sql = """
        SELECT q.ref_id,
          (SELECT count(DISTINCT (j.ref_id, substring(c.text FROM '^tick #([0-9]+):')))
            FROM live j JOIN chunks c ON c.ref_id = j.ref_id
            WHERE j.kind = 'job'
            AND j.meta->>'job_type' = 'quest_tick'
            AND j.meta#>>'{params,quest_id}' = q.ref_id::text
            AND c.chunk_kind = 'job_event' AND c.retired_at IS NULL
            AND c.text ~ '^tick #[0-9]+:'
            AND c.created_at >= %s AND c.created_at < %s),
          (SELECT count(*) FROM live j WHERE j.kind = 'job'
            AND j.meta->>'job_type' = ANY(%s)
            AND j.created_at >= %s AND j.created_at < %s
            AND (j.meta#>>'{params,quest_id}' = q.ref_id::text OR EXISTS (
              SELECT 1 FROM links l WHERE l.src_ref_id = j.parent_id
                AND l.dst_ref_id = q.ref_id AND l.relation = 'serves')))
        FROM live q WHERE q.kind = 'quest' AND q.state = 'active' ORDER BY q.ref_id
    """
    return conn.execute(
        common_sql + sql,
        (tick_since, tick_until, simulation_types, simulation_since, simulation_until),
    ).fetchall()


def draft_job_failure_head(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return chunk_kind and text: first summary or latest event. Reads no meta keys; also
    reads chunks.
    """
    # Each kind keeps its own tie-break: first summary, latest event.
    return conn.execute(
        "SELECT chunk_kind, text FROM chunks "
        "WHERE ref_id = %s AND chunk_kind IN ('job_summary', 'job_event') "
        "ORDER BY (chunk_kind = 'job_summary') DESC, "
        "         CASE WHEN chunk_kind = 'job_summary' "
        "              THEN ord ELSE -ord END ASC "
        "LIMIT 1",
        (job_id,),
    ).fetchone()
