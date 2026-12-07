"""Activity SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


def strategic_picks_7d(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str, root_r_sql: str
) -> list[tuple[Any, ...]]:
    """Count completions in each unpaused strategic subtree over seven days."""
    return conn.execute(f"""
            WITH RECURSIVE
              strat AS (
                SELECT r.ref_id
                  FROM refs r
                 WHERE r.kind = 'todo'
                   AND {r_visibility_sql}
                   AND r.retired_at IS NULL
                   AND {root_r_sql}
                   AND COALESCE((r.meta->>'rotation_root')::boolean, false)
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt
                         JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id
                          AND t.namespace = 'STATUS'
                          AND t.value = 'paused'
                   )
              ),
              subtree AS (
                SELECT s.ref_id AS ref_id, s.ref_id AS strategic_id FROM strat s
                UNION ALL
                SELECT r.ref_id, st.strategic_id
                  FROM refs r
                  JOIN subtree st ON r.parent_id = st.ref_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {r_visibility_sql}
              )
            SELECT st.strategic_id, count(e.event_id) AS picks_7d
              FROM subtree st
              LEFT JOIN ref_events e ON e.ref_id = st.ref_id
                                    AND e.event = 'status:done'
                                    AND e.ts >= now() - interval '7 days'
             GROUP BY st.strategic_id
            """).fetchall()


def todo_queue_counts(
    conn: Connection[Any] | Cursor[Any],
    *,
    b_visibility_sql: str,
    r_visibility_sql: str,
    direction_sql: str,
    terminal_statuses: list[str],
) -> tuple[Any, ...] | None:
    """Count open, waiting, blocked and asking todos."""
    return conn.execute(
        f"""
            SELECT
              count(*) FILTER (
                WHERE COALESCE(
                  (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                  'open'
                ) IN ('open', 'doing')
              ) AS open,
              count(*) FILTER (
                WHERE EXISTS (
                  SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                     AND t.value LIKE 'waiting-for:%%'
                ) AND NOT EXISTS (
                  SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id
                   WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'
                     AND s.value = ANY(%s)
                )
              ) AS waiting,
              count(*) FILTER (
                WHERE EXISTS (
                  SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
                   WHERE l.src_ref_id = r.ref_id AND l.relation = 'blocked-by'
                     AND b.retired_at IS NULL
                     AND {b_visibility_sql}
                )
              ) AS blocked,
              count(*) FILTER (
                WHERE EXISTS (
                  SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                     AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
                )
              ) AS asking
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND NOT {direction_sql}
            """,
        (terminal_statuses,),
    ).fetchone()


def memory_review_stamps(
    conn: Connection[Any] | Cursor[Any], *, todo_id: int
) -> list[tuple[Any, ...]]:
    """Read linked memories and their current-content review stamp tests."""
    return conn.execute(
        "SELECT m.ref_id, m.trust_confidence = 'considered' AND EXISTS ("
        "SELECT 1 FROM revisions rev "
        "CROSS JOIN LATERAL jsonb_array_elements(rev.trust_acts) act "
        "WHERE rev.target_kind = 'ref' AND rev.target_id = m.ref_id "
        "AND rev.at >= t.created_at "
        "AND act->>'action' = 'consider' "
        "AND act->'payload'->'kg_review'->>'verdict' IN ('ok', 'fixed') "
        "AND act->>'expected_sha' = precis_target_sha('ref', m.ref_id)) "
        "FROM refs t JOIN links l ON l.src_ref_id = t.ref_id "
        "JOIN refs m ON m.ref_id = l.dst_ref_id "
        "WHERE t.ref_id = %s AND l.relation = 'raises-concern-about' "
        "AND m.kind = 'memory' AND m.retired_at IS NULL "
        "ORDER BY m.ref_id",
        (todo_id,),
    ).fetchall()


def recent_project_citation(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Test for a live citation sharing a project tag in the last day."""
    return conn.execute(
        """
            SELECT EXISTS (
                SELECT 1 FROM refs cit
                  JOIN ref_tags rt_cit ON rt_cit.ref_id = cit.ref_id
                  JOIN tags t_cit ON t_cit.tag_id = rt_cit.tag_id
                 WHERE cit.kind = 'citation'
                   AND cit.retired_at IS NULL
                   AND t_cit.namespace = 'OPEN'
                   AND t_cit.value LIKE 'project:%%'
                   AND t_cit.value IN (
                       SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = %s AND t.namespace = 'OPEN'
                           AND t.value LIKE 'project:%%'
                   )
                   AND cit.created_at > now() - interval '24 hours'
            )
            """,
        (ref_id,),
    ).fetchone()


def stale_gripe_holds(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    hold_event: str,
    hold_tag: str,
    review_days: int,
    terminal_tags: list[str],
    limit: int,
    offset: int,
) -> list[tuple[Any, ...]]:
    """Read aged gripe holds, their latest event details and the total count."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.title, rt.created_at,
                   COALESCE(
                     (SELECT e.payload->>'set_by' FROM ref_events e
                       WHERE e.ref_id = r.ref_id AND e.event = %s
                         AND e.ts >= rt.created_at
                       ORDER BY e.event_id DESC LIMIT 1),
                     rt.principal, rt.set_by) AS set_by,
                   (SELECT e.payload->>'reason' FROM ref_events e
                     WHERE e.ref_id = r.ref_id AND e.event = %s
                       AND e.ts >= rt.created_at
                     ORDER BY e.event_id DESC LIMIT 1),
                   (SELECT NULLIF(e.payload->>'review_by', '')
                     FROM ref_events e
                     WHERE e.ref_id = r.ref_id AND e.event = %s
                       AND e.ts >= rt.created_at
                     ORDER BY e.event_id DESC LIMIT 1),
                   count(*) OVER () AS total
            FROM refs r
            JOIN ref_tags rt ON rt.ref_id = r.ref_id
            JOIN tags t ON t.tag_id = rt.tag_id
            WHERE r.kind = 'gripe' AND r.retired_at IS NULL
              AND {r_visibility_sql}
              AND t.namespace = 'OPEN' AND t.value = %s
              AND rt.created_at < now() - make_interval(days => %s)
              AND NOT EXISTS (
                SELECT 1 FROM ref_tags x JOIN tags xt ON xt.tag_id = x.tag_id
                WHERE x.ref_id = r.ref_id
                  AND xt.namespace || ':' || xt.value = ANY(%s))
            ORDER BY rt.created_at, r.ref_id
            LIMIT %s OFFSET %s
            """,
        (
            hold_event,
            hold_event,
            hold_event,
            hold_tag,
            review_days,
            terminal_tags,
            limit,
            offset,
        ),
    ).fetchall()
