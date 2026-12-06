"""Job-row live factory SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor


def live_lane_counts(
    conn: Connection | Cursor, *, job_type: str, terminal_statuses: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return lane, count. Reads meta keys: lane, job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
            SELECT r.meta->>'lane', count(*)
              FROM refs r
             WHERE r.kind = 'job'
               AND r.retired_at IS NULL
               AND r.meta->>'job_type' = %s
               AND r.meta ? 'lane'
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value = ANY(%s)
                   )
             GROUP BY 1
            """,
        (job_type, terminal_statuses),
    ).fetchall()


def fix_chain_live(
    conn: Connection | Cursor, *, plan_tag: str, active_hours: float
) -> tuple[Any, ...] | None:
    """Return open-node exists, recent activity. Reads meta keys: none. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
                WITH nodes AS (
                    SELECT n.ref_id, n.updated_at FROM refs n
                      JOIN ref_tags pt ON pt.ref_id = n.ref_id
                      JOIN tags p ON p.tag_id = pt.tag_id
                                 AND p.namespace = 'OPEN' AND p.value = %s
                     WHERE n.kind = 'todo' AND n.retired_at IS NULL
                )
                SELECT
                  EXISTS (SELECT 1 FROM nodes
                            JOIN ref_tags st ON st.ref_id = nodes.ref_id
                            JOIN tags s ON s.tag_id = st.tag_id
                                       AND s.namespace = 'STATUS'
                                       AND s.value IN ('open', 'doing')),
                  COALESCE((SELECT max(g) FROM (
                      SELECT updated_at AS g FROM nodes
                      UNION ALL
                      SELECT st.created_at FROM nodes
                        JOIN ref_tags st ON st.ref_id = nodes.ref_id
                        JOIN tags s ON s.tag_id = st.tag_id
                                   AND s.namespace = 'STATUS'
                      UNION ALL
                      SELECT j.updated_at FROM refs j
                        JOIN nodes ON j.parent_id = nodes.ref_id
                       WHERE j.kind = 'job'
                  ) a) > now() - %s * interval '1 hour', false)
                """,
        (plan_tag, active_hours),
    ).fetchone()


def plan_idle_hours(
    conn: Connection | Cursor, *, node_ids: Sequence[int]
) -> tuple[Any, ...] | None:
    """Return hours since latest node, tag or job update. Reads meta keys: none. Also reads ref_tags, refs."""
    return conn.execute(
        """
            WITH nodes AS (SELECT ref_id, updated_at FROM refs WHERE ref_id = ANY(%s))
            SELECT extract(epoch FROM now() - max(g)) / 3600.0 FROM (
                SELECT updated_at AS g FROM nodes
                UNION ALL
                SELECT rt.created_at FROM nodes
                  JOIN ref_tags rt ON rt.ref_id = nodes.ref_id
                UNION ALL
                SELECT j.updated_at FROM refs j
                  JOIN nodes ON j.parent_id = nodes.ref_id
                 WHERE j.kind = 'job'
            ) a
            """,
        (node_ids,),
    ).fetchone()


def running_build_types(
    conn: Connection | Cursor, *, host: str
) -> list[tuple[Any, ...]]:
    """Return job_type, count. Reads meta keys: job_type, executor, lease_host. Also reads ref_tags, refs, tags."""
    return conn.execute(
        "SELECT r.meta->>'job_type', count(*) FROM refs r "
        "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
        "JOIN tags t USING (tag_id) WHERE r.kind = 'job' "
        "AND r.retired_at IS NULL AND r.meta->>'executor' = 'ssh_node' "
        "AND r.meta->>'lease_host' = %s "
        "AND t.namespace = 'STATUS' AND t.value = 'running' GROUP BY 1",
        (host,),
    ).fetchall()


def queued_build_supply(
    conn: Connection | Cursor,
    *,
    terminal_todo_statuses: Sequence[str],
    chain_params: Sequence[Any],
    chain_filter_sql: str,
) -> tuple[Any, ...] | None:
    """Return count. Reads job meta job_type and parent meta generate, plus the
    supplied chain filter. Also reads todo refs, ref_tags, tags and, through
    the optional chain filter, links.
    """
    return conn.execute(
        "SELECT count(*) FROM refs r JOIN ref_tags rt ON rt.ref_id = r.ref_id "
        "JOIN tags t USING (tag_id) WHERE r.kind = 'job' "
        "AND r.retired_at IS NULL AND r.meta->>'job_type' = 'run_slice' "
        "AND EXISTS (SELECT 1 FROM refs b WHERE b.ref_id = r.parent_id "
        "AND b.retired_at IS NULL AND NOT COALESCE(b.meta ? 'generate', FALSE) "
        "AND NOT EXISTS (SELECT 1 FROM ref_tags bt JOIN tags s USING (tag_id) "
        "WHERE bt.ref_id = b.ref_id AND s.namespace = 'STATUS' "
        "AND s.value = ANY(%s))) "
        "AND t.namespace = 'STATUS' AND t.value = 'queued'"
        + (
            # The inventory's validation, not metadata alone: the
            # meta-carrying ancestor must be a live plan root with a
            # related-to edge to the todo its source_todo names.
            chain_filter_sql
        ),
        (terminal_todo_statuses, *chain_params),
    ).fetchone()


def fresh_health_job(
    conn: Connection | Cursor, *, job_type: str, fresh_seconds: float
) -> tuple[Any, ...] | None:
    """Return one when a fresh pending job exists. Reads meta keys: job_type. Also reads ref_tags, refs, tags."""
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


def live_job_parents(
    conn: Connection | Cursor,
    *,
    parent_ids: Sequence[int],
    terminal_statuses: Sequence[str],
) -> list[tuple[Any, ...]]:
    """Return parent_id. Reads meta keys: none. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
            SELECT DISTINCT j.parent_id FROM refs j
             WHERE j.kind = 'job' AND j.retired_at IS NULL
               AND j.parent_id = ANY(%s)
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                        AND t.value = ANY(%s))
            """,
        (parent_ids, terminal_statuses),
    ).fetchall()


def started_slices(
    conn: Connection | Cursor,
    *,
    terminal_statuses: Sequence[str],
    branch_files_key: str,
    branch_head_key: str,
    attempt_free_key: str,
    failed_run_statuses: Sequence[str],
    dead_land_statuses: Sequence[str],
    ruling_statuses: Sequence[str],
) -> list[tuple[Any, ...]]:
    """Return todo ref_id, landing, pending, branch files, branch head, land heads,
    run count. Reads job meta job_type, params.head, the supplied attempt-free
    key, host_refusal and host_fault; todo meta pending_land.head, generate,
    and the supplied branch-files and branch-head keys. Also reads todo refs,
    ref_tags and tags.
    """
    return conn.execute(
        """
            WITH live AS (
                SELECT j.parent_id, bool_or(j.meta->>'job_type' = 'land_slice')
                       AS landing,
                       array_agg(DISTINCT j.meta->'params'->>'head')
                           FILTER (WHERE j.meta->>'job_type' = 'land_slice')
                           AS land_heads
                  FROM refs j
                 WHERE j.kind = 'job' AND j.retired_at IS NULL
                   AND j.meta->>'job_type' IN ('run_slice', 'land_slice')
                   AND j.parent_id IS NOT NULL
                   AND (j.meta->>'job_type' = 'land_slice' OR EXISTS (
                         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                          WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                            AND t.value = 'running'))
                   AND NOT EXISTS (
                         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                          WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                            AND t.value = ANY(%s))
                 GROUP BY j.parent_id
            ),
            candidates AS (
                SELECT parent_id AS ref_id FROM live
                UNION
                SELECT ref_id FROM refs
                 WHERE kind = 'todo' AND retired_at IS NULL
                   AND jsonb_typeof(meta->'pending_land') = 'object'
            )
            SELECT r.ref_id, COALESCE(live.landing, FALSE),
                   (jsonb_typeof(r.meta->'pending_land') = 'object'
                    AND NOT (COALESCE(land_dead.dead, FALSE)
                             AND land_dead.job_head IS NOT DISTINCT FROM
                                 (r.meta->'pending_land'->>'head'))),
                   r.meta->%s,
                   r.meta->>%s,
                   CASE WHEN live.landing THEN live.land_heads
                        ELSE ARRAY[r.meta->'pending_land'->>'head'] END,
                   (SELECT count(*) FROM refs j
                     WHERE j.kind = 'job' AND j.retired_at IS NULL
                       AND j.parent_id = r.ref_id
                       AND j.meta->>'job_type' = 'run_slice'
                       AND NOT COALESCE(j.meta ? %s, FALSE)
                       AND NOT COALESCE(j.meta ? 'host_refusal', FALSE)
                       AND NOT COALESCE(j.meta ? 'host_fault', FALSE)
                       AND EXISTS (
                             SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                              WHERE rt.ref_id = j.ref_id
                                AND t.namespace = 'STATUS'
                                AND t.value = ANY(%s)))
              FROM candidates c
              JOIN refs r ON r.ref_id = c.ref_id
              LEFT JOIN live ON live.parent_id = r.ref_id
              LEFT JOIN LATERAL (
                  SELECT EXISTS (
                             SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                              WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                                AND t.value = ANY(%s)) AS dead,
                         j.meta->'params'->>'head' AS job_head
                    FROM refs j
                   WHERE j.kind = 'job' AND j.retired_at IS NULL
                     AND j.meta->>'job_type' = 'land_slice'
                     AND j.parent_id = r.ref_id AND j.parent_id IS NOT NULL
                     AND jsonb_typeof(r.meta->'pending_land') = 'object'
                   ORDER BY j.ref_id DESC LIMIT 1
              ) land_dead ON TRUE
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND NOT COALESCE(r.meta ? 'generate', FALSE)
               AND (live.parent_id IS NOT NULL
                    OR NOT (COALESCE(land_dead.dead, FALSE)
                            AND land_dead.job_head IS NOT DISTINCT FROM
                                (r.meta->'pending_land'->>'head')))
               AND NOT EXISTS (
                         SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                          WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                            AND t.value = ANY(%s))
            """,
        (
            terminal_statuses,
            branch_files_key,
            branch_head_key,
            attempt_free_key,
            failed_run_statuses,
            dead_land_statuses,
            ruling_statuses,
        ),
    ).fetchall()


def stale_gripe_claims(
    conn: Connection | Cursor, *, gripe_id: int | None, terminal_statuses: Sequence[str]
) -> list[tuple[Any, ...]]:
    """Return ref_id, tag value, tag created_at, tag expires_at. Reads meta keys: none. Also reads links, ref_tags, refs, tags."""
    return conn.execute(
        """
        SELECT r.ref_id, t.value, rt.created_at, rt.expires_at
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'gripe' AND r.retired_at IS NULL
           AND (%s::bigint IS NULL OR r.ref_id = %s::bigint)
           AND t.namespace = 'OPEN' AND t.value LIKE 'claimed-by:%%'
           AND EXISTS (SELECT 1 FROM ref_tags s JOIN tags st USING (tag_id)
                        WHERE s.ref_id = r.ref_id AND st.namespace = 'STATUS'
                          AND st.value = 'fixing')
           AND NOT EXISTS (
                 SELECT 1 FROM refs j
                  WHERE j.kind = 'job' AND j.retired_at IS NULL
                    AND (j.parent_id = r.ref_id OR EXISTS (
                          SELECT 1 FROM links l
                           WHERE l.src_ref_id = j.ref_id
                             AND l.dst_ref_id = r.ref_id
                             AND l.relation = 'fixes'))
                    AND NOT EXISTS (
                          SELECT 1 FROM ref_tags js JOIN tags jt USING (tag_id)
                           WHERE js.ref_id = j.ref_id AND jt.namespace = 'STATUS'
                             AND jt.value = ANY(%s)))
         ORDER BY r.ref_id, t.value
        """,
        (gripe_id, gripe_id, terminal_statuses),
    ).fetchall()


def plan_deploy_jobs(
    conn: Connection | Cursor, *, plan_tag: str
) -> list[tuple[Any, ...]]:
    """Return ref_id. Reads meta keys: job_type. Also reads ref_tags, refs, tags."""
    return conn.execute(
        """
            SELECT j.ref_id FROM refs j
              JOIN refs m ON m.ref_id = j.parent_id
              JOIN ref_tags rt ON rt.ref_id = m.ref_id
              JOIN tags t USING (tag_id)
             WHERE j.kind = 'job' AND j.retired_at IS NULL
               AND j.meta ->> 'job_type' = 'release_deploy'
               AND m.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value = %s
            """,
        (plan_tag,),
    ).fetchall()


def release_leg_activity(
    conn: Connection | Cursor, *, job_types: Sequence[str], plan_tag: str
) -> list[tuple[Any, ...]]:
    """Return ref_id, created_at, updated_at, last_event. Reads meta keys: job_type. Also reads chunks, ref_tags, refs, tags."""
    return conn.execute(
        """
            SELECT j.ref_id, j.created_at, j.updated_at,
                   (SELECT MAX(c.created_at) FROM chunks c
                     WHERE c.ref_id = j.ref_id AND c.retired_at IS NULL
                       AND c.chunk_kind = 'job_event') AS last_event
              FROM refs j
              JOIN refs m ON m.ref_id = j.parent_id
              JOIN ref_tags rt ON rt.ref_id = m.ref_id
              JOIN tags t USING (tag_id)
             WHERE j.kind = 'job' AND j.retired_at IS NULL
               AND j.meta ->> 'job_type' = ANY(%s)
               AND m.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value = %s
            """,
        (job_types, plan_tag),
    ).fetchall()


#: The live ``release_deploy`` lookup, lifted out of
#: :func:`live_deploy_job` so tests can EXPLAIN the exact text issued
#: (gr685472 — this shape walked every job row). The partial index
#: ``refs_job_release_deploy_idx`` (migration 0331) only applies while
#: this WHERE clause implies its predicate, so edit one, keep the other
#: in step; ``'release_deploy'`` stays a literal — a bound parameter is
#: opaque to the implication check.
_LIVE_DEPLOY_JOB_SQL = """
SELECT j.ref_id FROM refs j
 WHERE j.kind = 'job' AND j.retired_at IS NULL
   AND j.meta ->> 'job_type' = 'release_deploy'
 ORDER BY j.ref_id DESC
 LIMIT 50
"""


def deploy_job_candidates(conn: Connection | Cursor) -> list[tuple[Any, ...]]:
    """Return ref_id. Reads meta keys: job_type. Also reads refs."""
    return conn.execute(_LIVE_DEPLOY_JOB_SQL).fetchall()


#: The candidate-row statement, lifted out of :func:`_rows` so tests can
#: EXPLAIN the exact text the lease scan issues (gr685472). The partial
#: index ``refs_job_repo_lease_idx`` (migration 0331) only applies while
#: this WHERE clause implies its predicate — the ``meta ? 'repo_lease'``
#: line is the clause the index keys on (the ``->> 'repo'`` comparisons
#: that follow cannot prove it), so edit one, keep the other in step.
#: The lease-key names are literals, not params: a bound parameter is
#: opaque to the partial-index implication check.
_CANDIDATE_SQL = """
SELECT j.ref_id, j.meta FROM refs j
 WHERE j.kind = 'job' AND j.retired_at IS NULL
   AND j.meta ->> 'job_type' = %s
   AND (j.meta ? 'repo_lease' OR j.meta ? 'repo_lease_wanted')
   AND (j.meta -> 'repo_lease' ->> 'repo' = %s
        OR j.meta -> 'repo_lease_wanted' ->> 'repo' = %s)
 ORDER BY j.ref_id DESC
 LIMIT %s
"""


def repo_lease_candidates(
    conn: Connection | Cursor, *, job_type: str, repo: str, limit: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, meta. Reads meta keys: job_type, repo_lease, repo, repo_lease_wanted. Also reads refs."""
    return conn.execute(_CANDIDATE_SQL, (job_type, repo, repo, limit)).fetchall()


def adoption_children(
    conn: Connection | Cursor, *, parent_id: int
) -> list[tuple[Any, ...]]:
    """Return ref_id, kind. Reads no meta keys. Also reads child todo refs."""
    return conn.execute(
        "SELECT ref_id, kind FROM refs WHERE parent_id = %s "
        "AND retired_at IS NULL AND kind IN ('todo', 'job')",
        (parent_id,),
    ).fetchall()


def breaker_wait_started(
    conn: Connection | Cursor, *, job_id: int, event_prefix: str
) -> tuple[Any, ...] | None:
    """Return minimum created_at of a breaker-wait event for the tick job. Reads no meta
    keys; also reads chunks.
    """
    return conn.execute(
        """
            SELECT min(created_at) FROM chunks
             WHERE ref_id = %s AND chunk_kind = 'job_event' AND retired_at IS NULL
               AND starts_with(text, %s)
            """,
        (
            job_id,
            event_prefix,
        ),
    ).fetchone()
