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


def gripe_count_last_hour(
    conn: Connection[Any] | Cursor[Any],
) -> tuple[Any, ...] | None:
    """Count live gripes filed in the last hour."""
    return conn.execute(
        "SELECT count(*) FROM refs WHERE kind = 'gripe' "
        "AND retired_at IS NULL "
        "AND created_at > now() - interval '1 hour'"
    ).fetchone()


def filers_over_hourly_cap(
    conn: Connection[Any] | Cursor[Any], *, flood_tag: str, per_filer: int
) -> list[tuple[Any, ...]]:
    """Read hourly filer counts and unflagged records beyond the cap."""
    return conn.execute(
        """
                WITH recent AS (
                  SELECT r.ref_id, r.created_at,
                         (SELECT t.value FROM ref_tags rt
                            JOIN tags t ON t.tag_id = rt.tag_id
                           WHERE rt.ref_id = r.ref_id
                             AND t.namespace = 'OPEN'
                             AND (t.value LIKE 'source:%%'
                                  OR t.value LIKE 'agent:%%')
                           ORDER BY t.value LIMIT 1) AS filer,
                         EXISTS (SELECT 1 FROM ref_tags frt
                                   JOIN tags ft ON ft.tag_id = frt.tag_id
                                  WHERE frt.ref_id = r.ref_id
                                    AND ft.value = %s
                                    AND ft.namespace IN ('OPEN', 'FLAG'))
                           AS has_flood
                    FROM refs r
                   WHERE r.kind = 'gripe' AND r.retired_at IS NULL
                     AND r.created_at > now() - interval '1 hour'
                ), ranked AS (
                  SELECT ref_id, filer, has_flood,
                         row_number() OVER (PARTITION BY filer
                                            ORDER BY created_at, ref_id) AS rn
                    FROM recent
                   WHERE filer IS NOT NULL
                )
                SELECT filer, count(*) AS n,
                       array_agg(ref_id ORDER BY rn)
                         FILTER (WHERE rn > %s AND NOT has_flood) AS over_ids
                  FROM ranked
                 GROUP BY filer
                HAVING count(*) > %s
                """,
        (flood_tag, per_filer, per_filer),
    ).fetchall()


def friction_outcome_counts(
    conn: Connection[Any] | Cursor[Any],
) -> tuple[Any, ...] | None:
    """Count friction filings, released groups and aged-out groups."""
    return conn.execute("""
                SELECT count(*) FILTER (
                         WHERE r.meta->>'footer_friction' = 'true'
                            OR r.meta->>'write_friction' = 'true') AS filed,
                       count(*) FILTER (
                         WHERE r.meta->'friction'->>'outcome' = 'released')
                           AS released,
                       count(*) FILTER (
                         WHERE r.meta->'friction'->>'outcome' = 'aged_out')
                           AS aged_out
                  FROM refs r
                 WHERE r.kind = 'gripe' AND r.retired_at IS NULL
                """).fetchone()


def gripe_ask_settlement_stamps(
    conn: Connection[Any] | Cursor[Any],
    *,
    answered_ask_from_sql: str,
    recommend_before_sql: str,
    recommend_after_sql: str,
    ruling_chunk_kinds: list[str],
    ruling_pattern: str,
    comment_kind: str,
    spec_prefix: str,
    digest: str,
    terminal_statuses: list[str],
    answer_pattern: str,
    recommend_prefix: str,
) -> list[tuple[Any, ...]]:
    """Read ruling-tag generations, settlements and question timestamps."""
    return conn.execute(
        f"""
                    SELECT rt.ref_id, rt.created_at,
                           (SELECT max(c.created_at) FROM chunks c
                             WHERE c.ref_id = rt.ref_id
                               AND c.chunk_kind = ANY(%s)
                               AND c.text ~ %s) AS ruled_at,
                           (SELECT max(a.created_at) FROM refs a
                             WHERE a.kind = 'todo' AND a.retired_at IS NULL
                               AND a.meta->>'digest' = %s
                               AND a.meta->>'ask_of' = rt.ref_id::text
                               AND COALESCE(
                                     (SELECT st.value FROM ref_tags srt
                                        JOIN tags st ON st.tag_id = srt.tag_id
                                       WHERE srt.ref_id = a.ref_id
                                         AND st.namespace = 'STATUS' LIMIT 1),
                                     'open') <> ALL(%s)) AS ask_todo_at,
                           (SELECT st.value FROM ref_tags srt
                              JOIN tags st ON st.tag_id = srt.tag_id
                             WHERE srt.ref_id = rt.ref_id
                               AND st.namespace = 'STATUS' LIMIT 1) AS gstatus,
                           (SELECT max(ac.created_at) {answered_ask_from_sql}
                              ) AS answered_at,
                           (SELECT max(c.created_at) FROM chunks c
                             WHERE c.ref_id = rt.ref_id
                               AND c.chunk_kind = %s
                               AND c.text LIKE %s) AS spec_asked_at,
                           {recommend_before_sql} AS rec_before,
                           {recommend_after_sql} AS rec_after
                      FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE t.namespace = 'OPEN' AND t.value = 'reto:ask'
                       AND EXISTS (SELECT 1 FROM refs r
                                     WHERE r.ref_id = rt.ref_id
                                       AND r.kind = 'gripe'
                                       AND r.retired_at IS NULL)
                    """,
        (
            ruling_chunk_kinds,
            ruling_pattern,
            digest,
            terminal_statuses,
            terminal_statuses,
            answer_pattern,
            comment_kind,
            spec_prefix,
            comment_kind,
            recommend_prefix,
            terminal_statuses,
            answer_pattern,
            comment_kind,
            recommend_prefix,
            terminal_statuses,
            answer_pattern,
        ),
    ).fetchall()


def answered_ask_from_sql(*, g: str) -> str:
    """Build the answered linked-ask FROM and WHERE fragment."""
    return f"""FROM refs a
                  JOIN chunks ac ON ac.ref_id = a.ref_id
                 WHERE a.kind = 'todo' AND a.retired_at IS NULL
                   AND (a.meta->>'ask_of' = {g}::text
                        OR EXISTS (SELECT 1 FROM links l
                                     WHERE l.src_ref_id = {g}
                                       AND l.relation = 'blocked-by'
                                       AND l.dst_ref_id = a.ref_id))
                   AND (a.meta->>'ask_of' = {g}::text
                        OR jsonb_typeof(a.meta->'ask') = 'object'
                        OR EXISTS (SELECT 1 FROM ref_tags art
                                     JOIN tags at ON at.tag_id = art.tag_id
                                    WHERE art.ref_id = a.ref_id
                                      AND at.namespace = 'OPEN'
                                      AND (at.value = 'ask-user'
                                           OR at.value LIKE 'ask-user:%%')))
                   AND COALESCE(
                         (SELECT st.value FROM ref_tags srt
                            JOIN tags st ON st.tag_id = srt.tag_id
                           WHERE srt.ref_id = a.ref_id
                             AND st.namespace = 'STATUS' LIMIT 1),
                         'open') = ANY(%s)
                   AND ac.retired_at IS NULL
                   AND ((ac.chunk_kind = 'todo_comment'
                         AND lower(ltrim(ac.text)) LIKE 'answer:%%')
                     OR (ac.chunk_kind = 'todo_body'
                         AND ac.text ~* %s))"""


def count_matching_records(
    conn: Connection[Any] | Cursor[Any], *, clauses: list[str], filter_params: list[Any]
) -> tuple[Any, ...] | None:
    """Count records using the supplied predicates and bound values."""
    return conn.execute(
        "SELECT count(*) FROM refs r WHERE " + " AND ".join(clauses), filter_params
    ).fetchone()


def write_friction_count_last_hour(
    conn: Connection[Any] | Cursor[Any],
) -> tuple[Any, ...] | None:
    """Count write-friction filings within the rolling hour."""
    return conn.execute(
        """SELECT count(*)
             FROM refs r
            WHERE r.kind = 'gripe'
              AND r.created_at > statement_timestamp() - interval '1 hour'
              AND (
                  r.meta->>'write_friction' = 'true'
                  OR (
                      EXISTS (
                          SELECT 1 FROM ref_tags rt
                          JOIN tags t ON t.tag_id = rt.tag_id
                          WHERE rt.ref_id = r.ref_id
                            AND t.namespace = 'OPEN' AND t.value = 'friction'
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM ref_tags rt
                          JOIN tags t ON t.tag_id = rt.tag_id
                          WHERE rt.ref_id = r.ref_id
                            AND t.namespace = 'OPEN'
                            AND t.value = 'source:agent_ro'
                      )
                  )
              )"""
    ).fetchone()


def moot_since_triage_sql() -> str:
    """Build the predicate for a moot comment newer than triage and status."""
    return (
        "EXISTS (SELECT 1 FROM chunks mc WHERE mc.ref_id = r.ref_id "
        "AND mc.chunk_kind = 'gripe_comment' AND mc.text LIKE %s "
        "AND mc.created_at > GREATEST("
        "COALESCE((SELECT max(tc.created_at) FROM chunks tc "
        "WHERE tc.ref_id = r.ref_id AND tc.chunk_kind = 'gripe_comment' "
        "AND tc.text LIKE %s), '-infinity'::timestamptz), "
        "COALESCE((SELECT max(mst.created_at) FROM ref_tags mst "
        "JOIN tags ms ON ms.tag_id = mst.tag_id "
        "WHERE mst.ref_id = r.ref_id AND ms.namespace = 'STATUS'), "
        "'-infinity'::timestamptz)))"
    )


def tree_billed_cost(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, max_depth: int
) -> tuple[Any, ...] | None:
    """Sum billed nonlocal calls across the bounded ancestor-rooted tree."""
    return conn.execute(
        """
            WITH RECURSIVE up (ref_id, parent_id, depth) AS (
                SELECT r.ref_id, r.parent_id, 0
                  FROM refs r WHERE r.ref_id = %(id)s
                UNION ALL
                SELECT p.ref_id, p.parent_id, u.depth + 1
                  FROM up u JOIN refs p ON p.ref_id = u.parent_id
                 WHERE u.depth < %(max_depth)s
            ),
            root AS (
                SELECT ref_id FROM up ORDER BY depth DESC LIMIT 1
            ),
            down (ref_id, depth) AS (
                SELECT ref_id, 0 FROM root
                UNION ALL
                SELECT c.ref_id, d.depth + 1
                  FROM down d JOIN refs c ON c.parent_id = d.ref_id
                 WHERE d.depth < %(max_depth)s
            )
            SELECT COALESCE(SUM(l.cost_usd), 0)::float
              FROM llm_call_log l
             WHERE l.cost_usd IS NOT NULL
               AND l.placement IS DISTINCT FROM 'local'
               AND l.ref_id IN (SELECT ref_id FROM down)
            """,
        {"id": ref_id, "max_depth": max_depth},
    ).fetchone()


def latest_status_stamp(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> tuple[Any, ...] | None:
    """Read the newest STATUS tag timestamp among the supplied records."""
    return conn.execute(
        """
            SELECT max(rt.created_at) FROM ref_tags rt
              JOIN tags t USING (tag_id)
             WHERE rt.ref_id = ANY(%s) AND t.namespace = 'STATUS'
            """,
        (ref_ids,),
    ).fetchone()


def latest_status_stamps(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read each supplied record's newest STATUS tag timestamp."""
    return conn.execute(
        """
        SELECT rt.ref_id, max(rt.created_at)
          FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = ANY(%s) AND t.namespace = 'STATUS'
         GROUP BY rt.ref_id
        """,
        (ref_ids,),
    ).fetchall()


def nightly_test_gripe_report_times(
    conn: Connection[Any] | Cursor[Any], *, test_gripe_sql: str, root: int | None
) -> list[tuple[Any, ...]]:
    """Read matching nightly test gripes and their newest report times."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.meta->'ci'->>'sig', GREATEST(r.created_at,
                   (SELECT MAX(c.created_at) FROM chunks c WHERE c.ref_id = r.ref_id
                      AND c.chunk_kind = 'gripe_comment' AND c.text LIKE 'seen again:%%'))
              FROM refs r
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL AND ({test_gripe_sql})
               AND (%s::bigint IS NULL OR EXISTS (
                    SELECT 1 FROM links l WHERE l.src_ref_id = %s
                      AND l.dst_ref_id = r.ref_id AND l.relation = 'related-to'
                      AND 1 = (SELECT count(*) FROM links other
                               JOIN refs source ON source.ref_id = other.dst_ref_id
                               WHERE other.src_ref_id = l.src_ref_id
                                 AND other.relation = 'related-to'
                                 AND source.kind IN ('gripe', 'todo')
                                 AND source.retired_at IS NULL)))
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                    WHERE rt.ref_id = r.ref_id AND t.namespace IN ('OPEN', 'FLAG')
                      AND t.value = 'hold:no-autoclose')
            """,
        (root, root),
    ).fetchall()


def citations_created_since(
    conn: Connection[Any] | Cursor[Any], *, tag: str, since: str
) -> tuple[Any, ...] | None:
    """Count live citations with an open tag created since the supplied time."""
    return conn.execute(
        """
                SELECT count(*) FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'citation' AND r.retired_at IS NULL
                   AND t.namespace = 'OPEN' AND t.value = %s
                   AND r.created_at >= %s
                """,
        (tag, since),
    ).fetchone()


def findings_created_since(
    conn: Connection[Any] | Cursor[Any], *, tag: str, since: str
) -> tuple[Any, ...] | None:
    """Count live findings with an open tag created since the supplied time."""
    return conn.execute(
        """
                SELECT count(*) FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'finding' AND r.retired_at IS NULL
                   AND t.namespace = 'OPEN' AND t.value = %s
                   AND r.created_at >= %s
                """,
        (tag, since),
    ).fetchone()


def todo_children_created_since(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int, since: str
) -> tuple[Any, ...] | None:
    """Count live todo children created since the supplied time."""
    return conn.execute(
        "SELECT count(*) FROM refs WHERE parent_id = %s AND kind = 'todo' "
        "AND retired_at IS NULL AND created_at >= %s",
        (parent_id, since),
    ).fetchone()


def final_latched_todo_count(
    conn: Connection[Any] | Cursor[Any], *, terminal_statuses: list[str]
) -> tuple[Any, ...] | None:
    """Count nonterminal todos carrying the final child-failure latch."""
    return conn.execute(
        """
            SELECT count(*)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND t.value = 'child-failed-final'
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
            """,
        (terminal_statuses,),
    ).fetchone()


def repeated_events_last_day(
    conn: Connection[Any] | Cursor[Any], *, min_events: int
) -> list[tuple[Any, ...]]:
    """Read event sources exceeding a daily count, excluding schedule closes."""
    return conn.execute(
        """
            SELECT ref_id, source,
                   (array_agg(event ORDER BY ts DESC))[1] AS last_event,
                   count(*)::int AS n
              FROM ref_events
             WHERE ts > now() - interval '24 hours'
               AND NOT (source = 'schedule' AND event = 'close')
             GROUP BY ref_id, source
            HAVING count(*) > %s
             ORDER BY count(*) DESC
             LIMIT 50
            """,
        (min_events,),
    ).fetchall()


def schedule_delivery_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, stamp: str
) -> tuple[Any, ...] | None:
    """Read a marker for a schedule delivery carrying the supplied tick stamp."""
    return conn.execute(
        """
        SELECT 1 FROM ref_events
         WHERE ref_id = %s AND source = 'schedule' AND event = 'deliver'
           AND payload->>'tick' = %s
         LIMIT 1
        """,
        (ref_id, stamp),
    ).fetchone()


def newest_event_time(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, source: str, event: str
) -> Any:
    """The time of a record's newest event of one source and name, or None."""
    row = conn.execute(
        "SELECT ts FROM ref_events WHERE ref_id = %s AND source = %s AND event = %s "
        "ORDER BY ts DESC, event_id DESC LIMIT 1",
        (ref_id, source, event),
    ).fetchone()
    return row[0] if row else None


def open_auto_check_count(
    conn: Connection[Any] | Cursor[Any], *, open_statuses: list[str]
) -> tuple[Any, ...] | None:
    """Count live todos with automatic checks in the supplied statuses."""
    return conn.execute(
        """
            SELECT count(*) FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND r.meta ? 'auto_check'
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id
                         AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open'
                   ) = ANY(%s)
            """,
        (open_statuses,),
    ).fetchone()
