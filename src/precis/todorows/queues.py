"""Queues SQL on the caller's connection or cursor."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from psycopg import Connection, Cursor


def strategic_roots(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str, root_r_sql: str
) -> list[tuple[Any, ...]]:
    """Read live strategic root ids, titles and status values."""
    return conn.execute(f"""
            SELECT r.ref_id, r.title,
                   (SELECT t.value FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND t.namespace = 'STATUS'
                     LIMIT 1) AS status
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND {root_r_sql}
               AND COALESCE((r.meta->>'rotation_root')::boolean, false)
             ORDER BY r.ref_id
            """).fetchall()


def scratch_owned_by(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str, owner_tag: str
) -> list[tuple[Any, ...]]:
    """Read live scratch memories carrying the supplied owner tag."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.title
              FROM refs r
             WHERE r.kind = 'memory'
               AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'SPACE' AND t.value = 'scratch')
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'OPEN' AND t.value = %s)
             ORDER BY r.ref_id
            """,
        (owner_tag,),
    ).fetchall()


def doable_leaves(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    root_r_sql: str,
    p_visibility_sql: str,
    c_visibility_sql: str,
    b_visibility_sql: str,
    blocker_terminal_sql: str,
    exclusion_clause_sql: str,
    direction_sql: str,
    control_node_sql: str,
    under_clause_sql: str,
    tag_clause_sql: str,
    weight_sids: list[int],
    weight_vals: list[float],
    under_params: tuple[Any, ...],
    tag_params: tuple[Any, ...],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Select doable leaves using the caller's eligibility and ranking fragments."""
    return conn.execute(
        f"""
        WITH RECURSIVE
          strat AS (
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND {root_r_sql}
               AND COALESCE((r.meta->>'rotation_root')::boolean, false)
          ),
          subtree AS (
            SELECT s.ref_id AS ref_id, s.ref_id AS strategic_id FROM strat s
            UNION ALL
            SELECT r.ref_id, st.strategic_id
              FROM refs r JOIN subtree st ON r.parent_id = st.ref_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
          ),
          picks AS (
            SELECT st.strategic_id, count(e.event_id) AS picks_7d
              FROM subtree st
              LEFT JOIN ref_events e ON e.ref_id = st.ref_id
                                    AND e.event = 'status:done'
                                    AND e.ts >= now() - interval '7 days'
             GROUP BY st.strategic_id
          ),
          ancestry_paused AS (
            -- ref_ids whose ancestor chain contains a paused branch.
            SELECT DISTINCT r.ref_id
              FROM refs r
             WHERE {r_visibility_sql}
               AND EXISTS (
                 WITH RECURSIVE up(ref_id, parent_id) AS (
                     SELECT ref_id, parent_id FROM refs WHERE ref_id = r.ref_id
                     UNION ALL
                     SELECT p.ref_id, p.parent_id FROM refs p
                       JOIN up ON p.ref_id = up.parent_id
                      WHERE {p_visibility_sql}
                 )
                 SELECT 1 FROM up u
                   JOIN ref_tags rt ON rt.ref_id = u.ref_id
                   JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE t.namespace = 'STATUS' AND t.value = 'paused'
             )
          ),
          sv(strategic_id, w) AS (
            -- quest striving weight per strategic root (slice 2 reweighting).
            SELECT s, w FROM unnest(%s::bigint[], %s::float8[]) AS x(s, w)
          )
        SELECT
          r.ref_id, r.title, COALESCE(st.strategic_id, 0) AS strategic_id,
          COALESCE(p.picks_7d, 0) AS picks_7d,
          COALESCE(r.prio, 5) AS prio
          FROM refs r
          LEFT JOIN subtree st ON st.ref_id = r.ref_id
          LEFT JOIN picks p ON p.strategic_id = st.strategic_id
          LEFT JOIN sv ON sv.strategic_id = st.strategic_id
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND {r_visibility_sql}
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open'
               ) IN ('open', 'doing')
           AND NOT EXISTS (
               SELECT 1 FROM refs c WHERE c.parent_id = r.ref_id
                                      AND c.retired_at IS NULL
                                      AND {c_visibility_sql}
           )
           AND NOT EXISTS (
               SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
                WHERE l.src_ref_id = r.ref_id
                  AND l.relation = 'blocked-by'
                  AND b.retired_at IS NULL
                  AND {b_visibility_sql}
                  AND COALESCE(
                        (SELECT t.value FROM ref_tags rt2 JOIN tags t ON t.tag_id = rt2.tag_id
                          WHERE rt2.ref_id = b.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                        'open'
                      ) NOT IN {blocker_terminal_sql}
           )
           AND NOT EXISTS (
               -- ``_DOABLE_EXCLUSION_TAGS`` registry: every "robot
               -- stay away" reason in one place — waiting-for / ask-
               -- user / child-failed (Slice 5 bubble) / halt (explicit
               -- owner-applied marker). Adding a new exclusion form
               -- means appending to the registry above, no SQL edits
               -- needed here or in dispatch.
               SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                WHERE rt.ref_id = r.ref_id
                  AND t.namespace = 'OPEN'
                  AND {exclusion_clause_sql}
           )
           AND NOT EXISTS (
               SELECT 1 FROM ancestry_paused ap WHERE ap.ref_id = r.ref_id
           )
           -- Rotation fence (retire-dossier): a quest's direction todos
           -- are its attempt tree, not work — never doable.
           AND NOT {direction_sql}
           -- Slice 4: the recurring umbrella itself (``meta.schedule``
           -- set) is a folder, not an action; its spawned children are
           -- normal worker-mintable subtasks (no ``meta.schedule`` of
           -- their own) and pass through untouched.
           AND NOT (r.meta ? 'schedule')
           -- Plan control nodes (gate / loop / generator / phase) are the
           -- tick's to evaluate, never a leaf to work (gr559623).
           AND NOT {control_node_sql}
           {under_clause_sql}
           {tag_clause_sql}
         ORDER BY prio ASC,
                  ((picks_7d + 1) / (1 + COALESCE(sv.w, 0))) ASC,
                  r.ref_id ASC
         LIMIT %s
    """,
        (weight_sids, weight_vals) + under_params + tag_params + (limit,),
    ).fetchall()


def todos_matching_status(
    conn: Connection[Any] | Cursor[Any],
    *,
    where_sql: str,
    filter_params: list[Any],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read todo ids, status and titles with the supplied filter clauses."""
    return conn.execute(
        f"""
            SELECT r.ref_id,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) AS status,
                   r.title
              FROM refs r
             WHERE {where_sql}
             ORDER BY r.ref_id DESC
             LIMIT %s
            """,
        (*filter_params, limit),
    ).fetchall()


def todos_matching_filters(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_parent_id_visibility_sql: str,
    where_sql: str,
    filter_params: list[Any],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read todo ids, status, visible parent ids and titles with filters."""
    return conn.execute(
        f"""
            SELECT r.ref_id,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) AS status,
                   CASE WHEN {r_parent_id_visibility_sql} THEN r.parent_id END, r.title
              FROM refs r
             WHERE {where_sql}
             ORDER BY r.ref_id DESC
             LIMIT %s
            """,
        (*filter_params, limit),
    ).fetchall()


def todos_waiting_on(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read live waiting todos and their waiting-for tags."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.title,
                   array_agg(t.value) AS waits
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND t.namespace = 'OPEN'
               AND t.value LIKE 'waiting-for:%%'
               AND NOT EXISTS (
                 SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id
                  WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'
                    AND s.value = ANY(%s)
               )
             GROUP BY r.ref_id, r.title
             ORDER BY r.ref_id DESC
             LIMIT 50
            """,
        (terminal_statuses,),
    ).fetchall()


def blocked_records(
    conn: Connection[Any] | Cursor[Any],
    *,
    b_visibility_sql: str,
    blocker_terminal_sql: str,
    r_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Read blocked todos and gripes with their live, nonterminal blockers."""
    return conn.execute(f"""
            SELECT r.ref_id, r.kind, r.title,
                   array_agg(l.dst_ref_id ORDER BY l.dst_ref_id)
                       FILTER (WHERE l.dst_ref_id IS NOT NULL) AS blockers,
                   array_agg(b.kind ORDER BY l.dst_ref_id)
                       FILTER (WHERE l.dst_ref_id IS NOT NULL) AS blocker_kinds
              FROM refs r
              LEFT JOIN links l
                     ON l.src_ref_id = r.ref_id AND l.relation = 'blocked-by'
                    AND EXISTS (
                        SELECT 1 FROM refs b
                         WHERE b.ref_id = l.dst_ref_id
                           AND b.retired_at IS NULL
                           AND {b_visibility_sql}
                           AND COALESCE(
                                 (SELECT t.value FROM ref_tags rt
                                    JOIN tags t ON t.tag_id = rt.tag_id
                                   WHERE rt.ref_id = b.ref_id
                                     AND t.namespace = 'STATUS' LIMIT 1),
                                 'open'
                               ) NOT IN {blocker_terminal_sql}
                    )
              LEFT JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE r.kind IN ('todo', 'gripe') AND r.retired_at IS NULL
               AND {r_visibility_sql}
               -- Defensive parity with render_ask_user: a terminal leaf
               -- can't normally also be STATUS:blocked (closed-prefix
               -- replace), but a direct-SQL backfill could violate that —
               -- keep finished leaves out of the triage view regardless.
               -- Terminal vocabularies differ per kind (gr520237).
               AND CASE WHEN r.kind = 'gripe' THEN
                     COALESCE(
                       (SELECT t2.value FROM ref_tags rt2
                          JOIN tags t2 ON t2.tag_id = rt2.tag_id
                         WHERE rt2.ref_id = r.ref_id
                           AND t2.namespace = 'STATUS' LIMIT 1),
                       'open'
                     ) NOT IN ('done', 'wontfix')
                   ELSE
                     COALESCE(
                       (SELECT t2.value FROM ref_tags rt2
                          JOIN tags t2 ON t2.tag_id = rt2.tag_id
                         WHERE rt2.ref_id = r.ref_id
                           AND t2.namespace = 'STATUS' LIMIT 1),
                       'open'
                     ) NOT IN ('done', 'won''t-do')
                   END
             GROUP BY r.ref_id, r.kind, r.title
            HAVING count(l.dst_ref_id) > 0
                OR (r.kind = 'todo' AND EXISTS (
                    SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id
                       AND t.namespace = 'STATUS' AND t.value = 'blocked'
                ))
             ORDER BY r.ref_id DESC
             LIMIT 50
            """).fetchall()


def open_user_asks(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Read the newest fifty live user asks with their creation timestamps."""
    return conn.execute(f"""
            SELECT DISTINCT r.ref_id, r.title, r.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND t.namespace = 'OPEN'
               AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
             ORDER BY r.created_at DESC
             LIMIT 50
            """).fetchall()


def rescue_records(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read nonterminal todos and gripes carrying rescue tags."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.kind, r.title, min(t.value) AS rescue_tag
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind IN ('todo', 'gripe') AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs
                        JOIN tags s ON s.tag_id = rs.tag_id
                       WHERE rs.ref_id = r.ref_id AND s.namespace = 'STATUS'
                       LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             GROUP BY r.ref_id, r.kind, r.title
             ORDER BY rescue_tag, r.ref_id
            """,
        (terminal_statuses,),
    ).fetchall()


def recent_user_asks(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Read live user asks ordered by descending creation time, capped at fifty."""
    return conn.execute(f"""
            SELECT DISTINCT r.ref_id, r.title, r.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND t.namespace = 'OPEN'
               AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
             ORDER BY r.created_at DESC
             LIMIT 50
            """).fetchall()


def halted_todos(
    conn: Connection[Any] | Cursor[Any], *, r_visibility_sql: str
) -> list[tuple[Any, ...]]:
    """Read live halted todos, their budget values and ordered halt tags."""
    return conn.execute(f"""
            SELECT r.ref_id, r.title, r.created_at, r.meta->>'budget_usd',
                   array_agg(t.value ORDER BY t.value) AS halt_tags
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND t.namespace = 'OPEN'
               AND (t.value = 'halt' OR t.value LIKE 'halt:%%')
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) NOT IN ('done', 'won''t-do')
             GROUP BY r.ref_id, r.title, r.created_at, r.meta
             ORDER BY r.created_at DESC
             LIMIT 50
            """).fetchall()


def asks_waiting_on(
    conn: Connection[Any] | Cursor[Any],
    *,
    pending_thread_asks_sql: str,
    r_visibility_sql: str,
    acked_sql: str,
    ask_tags: list[str],
    include_closed_thread_decisions: bool,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Select asks, gripes, alerts and thread decisions awaiting classification."""
    return conn.execute(
        f"""
            WITH pending AS ({pending_thread_asks_sql})
            SELECT r.ref_id, r.kind, r.title, r.meta->'ask', r.created_at,
                   r.updated_at, r.meta->'ask_folded',
                   CASE WHEN r.kind = 'todo' THEN r.meta->'dup_parents' END,
                   COALESCE(
                         (SELECT t3.value FROM ref_tags rt3
                            JOIN tags t3 ON t3.tag_id = rt3.tag_id
                           WHERE rt3.ref_id = r.ref_id
                             AND t3.namespace = 'STATUS'
                           LIMIT 1),
                         'open') AS status, pending.ask_id IS NOT NULL
              FROM refs r LEFT JOIN pending ON pending.ask_id = r.ref_id
             WHERE r.kind IN ('todo', 'gripe', 'alert') AND r.retired_at IS NULL
               AND {r_visibility_sql}
               -- only alerts ever stamp resolved_at: a resolved alert
               -- leaves the list even without a terminal STATUS tag
               AND r.resolved_at IS NULL
               -- An ack silences every route into the asks model until expiry.
               AND (r.kind <> 'alert' OR NOT {acked_sql})
               AND (pending.ask_id IS NOT NULL OR (EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                          AND (t.value = ANY(%s) OR t.value LIKE 'ask-user:%%'
                               OR t.value LIKE 'for-reto:%%'
                               OR t.value LIKE 'rescue:%%'))
                    -- gr653289: a needs_spec gripe carrying reto:ask /
                    -- fix:reto waits on Reto's ruling, spec pass or not
                    OR (r.kind = 'gripe'
                        AND EXISTS (
                            SELECT 1 FROM ref_tags rt JOIN tags t
                              ON t.tag_id = rt.tag_id
                             WHERE rt.ref_id = r.ref_id
                               AND t.namespace = 'OPEN'
                               AND t.value IN ('reto:ask', 'fix:reto'))
                        AND EXISTS (
                            SELECT 1 FROM ref_tags rt JOIN tags t
                              ON t.tag_id = rt.tag_id
                             WHERE rt.ref_id = r.ref_id
                               AND t.namespace = 'STATUS'
                               AND t.value = 'needs_spec'))
                    -- every open alert is a candidate; _classify keeps
                    -- warn-or-higher outside _NOISY_ALERT_SOURCES
                    OR (r.kind = 'alert'
                        AND EXISTS (
                            SELECT 1 FROM ref_tags rt JOIN tags t
                              ON t.tag_id = rt.tag_id
                             WHERE rt.ref_id = r.ref_id
                               AND t.namespace = 'OPEN'
                               AND t.value = 'alert-state:open'))))
               -- The thread review keeps closed decisions as records.
               AND ((%s AND pending.ask_id IS NOT NULL) OR NOT EXISTS (
                   SELECT 1 FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                    WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS'
                      AND (t2.value = ANY(%s)
                           OR (r.kind = 'gripe' AND t2.value IN ('auto_verify', 'verify')))))
             ORDER BY r.ref_id
            """,
        (ask_tags, include_closed_thread_decisions, terminal_statuses),
    ).fetchall()


def pending_release_targets(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read nonterminal todos carrying release-target metadata."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.meta -> 'release_target', r.meta -> 'release',
                   r.created_at
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND r.meta ? 'release_target'
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2
                        JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS'
                       LIMIT 1),
                     'open') <> ALL(%s)
             ORDER BY r.ref_id
            """,
        (terminal_statuses,),
    ).fetchall()


def todos_waiting_for(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    waiting_tag: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read live todos carrying the supplied waiting tag, oldest first."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.title, r.created_at, r.updated_at
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND r.resolved_at IS NULL
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                      AND t.value = %s)
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2
                        JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS'
                       LIMIT 1),
                     'open') <> ALL(%s)
             ORDER BY r.created_at, r.ref_id
            """,
        (waiting_tag, terminal_statuses),
    ).fetchall()


def live_unresolved_records(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    blocker_terminal_sql: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read visible, unresolved records without a terminal blocker status."""
    return conn.execute(
        f"""
                SELECT r.ref_id, r.kind FROM refs r
                 WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
                   AND r.resolved_at IS NULL AND {r_visibility_sql}
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                          AND t.value IN {blocker_terminal_sql}
                   )
                """,
        (ref_ids,),
    ).fetchall()


def release_wait_asks(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    tag_pattern: str,
    carry_pattern: str,
    closed_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read open release-review asks matching the supplied tag patterns."""
    return conn.execute(
        f"""
            SELECT r.ref_id FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t USING (tag_id)
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND {r_visibility_sql}
               AND t.namespace = 'OPEN'
               AND (t.value = %s OR t.value LIKE %s)
               AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rs JOIN tags s USING (tag_id)
                  WHERE rs.ref_id = r.ref_id AND s.namespace = 'STATUS'
                    AND s.value = ANY(%s))
             ORDER BY r.ref_id
            """,
        (tag_pattern, carry_pattern, closed_statuses),
    ).fetchall()


def open_gripes_for_claim(
    conn: Connection[Any] | Cursor[Any],
    *,
    reopened_tag: str,
    claim_minutes: int,
    miss_pattern: str,
    miss_limit: int,
    flood_tag: str,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read open gripes eligible for a lease, reopened first."""
    return conn.execute(
        """
                SELECT r.ref_id,
                       EXISTS (SELECT 1 FROM ref_tags frt
                                 JOIN tags ft ON ft.tag_id = frt.tag_id
                                WHERE frt.ref_id = r.ref_id
                                  AND ft.value = %s
                                  AND ft.namespace IN ('OPEN', 'FLAG')) AS reopened
                  FROM refs r
                  JOIN ref_tags st ON st.ref_id = r.ref_id
                  JOIN tags s ON s.tag_id = st.tag_id
                             AND s.namespace = 'STATUS' AND s.value = 'open'
                 WHERE r.kind = 'gripe' AND r.retired_at IS NULL
                   AND (r.meta ? 'dup_parents'
                        OR r.created_at < now() - interval '2 hours')
                   AND (r.meta->'pipeline'->>'claimed_at' IS NULL
                        OR (r.meta->'pipeline'->>'claimed_at')::timestamptz
                           < now() - %s * interval '1 minute')
                   AND (r.meta->'pipeline'->>'triage_misses' IS NULL
                        OR r.meta->'pipeline'->>'triage_misses' !~ %s
                        OR (r.meta->'pipeline'->>'triage_misses')::int < %s)
                   AND (r.created_at <= now() - interval '1 hour'
                        OR NOT EXISTS (
                         SELECT 1 FROM ref_tags rt
                           JOIN tags t ON t.tag_id = rt.tag_id
                          WHERE rt.ref_id = r.ref_id
                            AND t.value = %s
                            AND t.namespace IN ('OPEN', 'FLAG')))
                 ORDER BY reopened DESC, r.created_at, r.ref_id
                 LIMIT %s
        """,
        (reopened_tag, claim_minutes, miss_pattern, miss_limit, flood_tag, limit),
    ).fetchall()


def gripes_missing_dispatch_inputs(
    conn: Connection[Any] | Cursor[Any],
    *,
    statuses: list[str],
    claim_minutes: int,
    miss_pattern: str,
    miss_limit: int,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read nonopen gripes missing severity or a fix tag."""
    return conn.execute(
        """
                SELECT r.ref_id
                  FROM refs r
                  JOIN ref_tags st ON st.ref_id = r.ref_id
                  JOIN tags s ON s.tag_id = st.tag_id
                             AND s.namespace = 'STATUS'
                             AND s.value = ANY(%s)
                 WHERE r.kind = 'gripe' AND r.retired_at IS NULL
                   AND (r.meta->'dispatch'->>'severity' IS NULL
                        OR NOT EXISTS (
                          SELECT 1 FROM ref_tags ft
                            JOIN tags f ON f.tag_id = ft.tag_id
                           WHERE ft.ref_id = r.ref_id
                             AND f.namespace IN ('OPEN', 'FLAG')
                             AND f.value LIKE 'fix:%%'))
                   AND (r.meta->'pipeline'->>'claimed_at' IS NULL
                        OR (r.meta->'pipeline'->>'claimed_at')::timestamptz
                           < now() - %s * interval '1 minute')
                   AND (r.meta->'pipeline'->>'triage_misses' IS NULL
                        OR r.meta->'pipeline'->>'triage_misses' !~ %s
                        OR (r.meta->'pipeline'->>'triage_misses')::int < %s)
                 ORDER BY r.created_at, r.ref_id
                 LIMIT %s
        """,
        (statuses, claim_minutes, miss_pattern, miss_limit, limit),
    ).fetchall()


def live_friction_groups(
    conn: Connection[Any] | Cursor[Any], *, group_tag: str, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read held and released nonterminal friction group keepers."""
    return conn.execute(
        """
            SELECT r.ref_id, r.created_at, coalesce(r.meta, '{}'::jsonb),
                   coalesce(r.title, ''),
                   coalesce((SELECT c.text FROM chunks c
                              WHERE c.ref_id = r.ref_id
                                AND c.chunk_kind = 'gripe_body'
                                AND c.retired_at IS NULL
                              ORDER BY c.ord LIMIT 1), '')
              FROM refs r
              JOIN ref_tags st ON st.ref_id = r.ref_id
              JOIN tags s ON s.tag_id = st.tag_id
                         AND s.namespace = 'STATUS'
              JOIN ref_tags grt ON grt.ref_id = r.ref_id
              JOIN tags g ON g.tag_id = grt.tag_id
                         AND g.namespace = 'OPEN' AND g.value = %s
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND (s.value = 'held' OR (
                   r.meta->'friction'->>'outcome' = 'released'
                   AND NOT (s.value = ANY(%s))
               ))
             ORDER BY r.created_at, r.ref_id
            """,
        (group_tag, terminal_statuses),
    ).fetchall()


def ungrouped_held_gripes(
    conn: Connection[Any] | Cursor[Any],
    *,
    friction_tag: str,
    group_tag: str,
    member_pattern: str,
    flood_tag: str,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read ungrouped held friction reports, oldest first."""
    return conn.execute(
        """
            SELECT r.ref_id, r.created_at,
                   coalesce(r.title, ''),
                   coalesce((SELECT c.text FROM chunks c
                              WHERE c.ref_id = r.ref_id
                                AND c.chunk_kind = 'gripe_body'
                                AND c.retired_at IS NULL
                              ORDER BY c.ord LIMIT 1), ''),
                   coalesce(r.meta, '{}'::jsonb),
                   (SELECT t.value FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                       AND t.value LIKE 'agent:%%'
                     ORDER BY t.value LIMIT 1) AS agent_tag
              FROM refs r
              JOIN ref_tags st ON st.ref_id = r.ref_id
              JOIN tags s ON s.tag_id = st.tag_id
                         AND s.namespace = 'STATUS' AND s.value = 'held'
              JOIN ref_tags frt ON frt.ref_id = r.ref_id
              JOIN tags fr ON fr.tag_id = frt.tag_id
                         AND fr.namespace = 'OPEN' AND fr.value = %s
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt
                       JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                        AND t.value = %s)
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt
                       JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                        AND t.value LIKE %s)
               AND (r.created_at <= now() - interval '1 hour'
                    OR NOT EXISTS (
                         SELECT 1 FROM ref_tags rt
                           JOIN tags t ON t.tag_id = rt.tag_id
                          WHERE rt.ref_id = r.ref_id
                            AND t.value = %s
                            AND t.namespace IN ('OPEN', 'FLAG')))
             ORDER BY r.created_at, r.ref_id
             LIMIT %s
            """,
        (friction_tag, group_tag, member_pattern, flood_tag, limit),
    ).fetchall()


def gripes_with_unsettled_asks(
    conn: Connection[Any] | Cursor[Any],
    *,
    answered_ask_from_sql: str,
    recommend_before_sql: str,
    recommend_after_sql: str,
    recommend_sql: str,
    ruling_chunk_kinds: list[str],
    ruling_pattern: str,
    comment_kind: str,
    spec_prefix: str,
    terminal_statuses: list[str],
    answer_pattern: str,
    recommend_prefix: str,
    settled_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read live gripes with unanswered ruling tags and question details."""
    return conn.execute(
        f"""
                    SELECT r.ref_id, r.title,
                           {recommend_sql},
                           (SELECT max(ac.created_at) {answered_ask_from_sql}
                              ) AS answered_at,
                           (SELECT max(c.created_at) FROM chunks c
                             WHERE c.ref_id = r.ref_id
                               AND c.chunk_kind = ANY(%s)
                               AND c.text ~ %s) AS ruled_at,
                           (SELECT max(c.created_at) FROM chunks c
                             WHERE c.ref_id = r.ref_id
                               AND c.chunk_kind = %s
                               AND c.text LIKE %s) AS spec_asked_at,
                           {recommend_before_sql} AS rec_before,
                           {recommend_after_sql} AS rec_after
                      FROM refs r
                     WHERE r.kind = 'gripe' AND r.retired_at IS NULL
                       AND EXISTS (SELECT 1 FROM ref_tags rt
                                     JOIN tags t ON t.tag_id = rt.tag_id
                                    WHERE rt.ref_id = r.ref_id
                                      AND t.namespace = 'OPEN'
                                      AND t.value = 'reto:ask')
                       AND COALESCE(
                             (SELECT t.value FROM ref_tags rt
                                JOIN tags t ON t.tag_id = rt.tag_id
                               WHERE rt.ref_id = r.ref_id
                                 AND t.namespace = 'STATUS'
                               LIMIT 1),
                             'open'
                           ) <> ALL(%s)
                       AND NOT EXISTS (SELECT 1 FROM chunks c
                                         WHERE c.ref_id = r.ref_id
                                           AND c.chunk_kind = ANY(%s)
                                           AND c.text ~ %s
                                           AND c.created_at > (SELECT rt.created_at
                                                                 FROM ref_tags rt
                                                                 JOIN tags t
                                                                   ON t.tag_id = rt.tag_id
                                                                WHERE rt.ref_id = r.ref_id
                                                                  AND t.namespace = 'OPEN'
                                                                  AND t.value = 'reto:ask'
                                                                LIMIT 1))
                     ORDER BY r.ref_id
                    """,
        (
            comment_kind,
            recommend_prefix,
            terminal_statuses,
            answer_pattern,
            ruling_chunk_kinds,
            ruling_pattern,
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
            settled_statuses,
            ruling_chunk_kinds,
            ruling_pattern,
        ),
    ).fetchall()


def check_lined_gripes(
    conn: Connection[Any] | Cursor[Any],
    *,
    scope: str,
    ids: Collection[int] | None,
    terminal_statuses: list[str],
    hold_tag: str,
    gripe_not_closed_sql: str,
) -> list[tuple[Any, ...]]:
    """Read live check-lined gripes."""
    params: list[Any] = ([list(ids)] if ids is not None else []) + [
        terminal_statuses,
        hold_tag,
    ]
    return conn.execute(
        "SELECT g.ref_id, g.title, g.meta->'fix' AS fix "
        "FROM refs g "
        "WHERE g.kind = 'gripe' AND g.retired_at IS NULL "
        + scope
        + "AND COALESCE(btrim(g.meta->'fix'->>'check'), '') <> '' "
        + gripe_not_closed_sql
        + " ORDER BY g.ref_id",
        params,
    ).fetchall()


def check_lined_fixing_todos(
    conn: Connection[Any] | Cursor[Any],
    *,
    scope: str,
    ids: Collection[int] | None,
    terminal_statuses: list[str],
    hold_tag: str,
    gripe_not_closed_sql: str,
    todo_check_lined_sql: str,
) -> list[tuple[Any, ...]]:
    """Read live check-lined fixing todos and their newest landed comment."""
    params: list[Any] = ([list(ids)] if ids is not None else []) + [
        terminal_statuses,
        hold_tag,
    ]
    return conn.execute(
        "SELECT g.ref_id, g.title, t.ref_id, t.meta->'fix' AS fix, "
        "EXISTS ("
        "SELECT 1 FROM ref_tags rt JOIN tags t2 ON t2.tag_id = rt.tag_id "
        "WHERE rt.ref_id = t.ref_id AND t2.namespace = 'STATUS' "
        "AND t2.value = 'done' "
        "AND (rt.expires_at IS NULL OR rt.expires_at > now())) AS done, "
        "(SELECT c.text FROM chunks c WHERE c.ref_id = t.ref_id "
        " AND c.chunk_kind = 'todo_comment' AND c.retired_at IS NULL "
        " AND c.text LIKE 'landed:%%' ORDER BY c.ord DESC LIMIT 1) "
        "FROM refs g "
        "JOIN links l ON l.dst_ref_id = g.ref_id AND l.relation = 'fixes' "
        "JOIN refs t ON t.ref_id = l.src_ref_id "
        "WHERE g.kind = 'gripe' AND g.retired_at IS NULL "
        + scope
        + "AND t.kind = 'todo' AND t.retired_at IS NULL "
        + todo_check_lined_sql
        + gripe_not_closed_sql
        + " ORDER BY g.ref_id, t.ref_id",
        params,
    ).fetchall()


def parked_gripes(conn: Connection[Any] | Cursor[Any]) -> list[tuple[Any, ...]]:
    """Read live parked gripe ids in ascending order."""
    return conn.execute(
        "SELECT r.ref_id FROM refs r "
        "JOIN ref_tags rt ON rt.ref_id = r.ref_id "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "AND t.namespace = 'STATUS' AND t.value = 'parked' "
        "WHERE r.kind = 'gripe' AND r.retired_at IS NULL "
        "ORDER BY r.ref_id"
    ).fetchall()


def moot_gripes_for_recheck(
    conn: Connection[Any] | Cursor[Any],
    *,
    moot_pattern: str,
    statuses: list[str],
    triage_pattern: str,
    limit: int,
    ci_signature_sql: str,
    moot_since_triage_sql: str,
    recheck_due_sql: str,
) -> list[tuple[Any, ...]]:
    """Read moot gripe candidates and their latest moot comments."""
    return conn.execute(
        f"""
            SELECT r.ref_id,
                   (SELECT mc.text FROM chunks mc
                     WHERE mc.ref_id = r.ref_id AND mc.chunk_kind = 'gripe_comment'
                       AND mc.text LIKE %s
                     ORDER BY mc.created_at DESC, mc.ord DESC LIMIT 1)
              FROM refs r
              JOIN ref_tags st ON st.ref_id = r.ref_id
              JOIN tags s ON s.tag_id = st.tag_id
                         AND s.namespace = 'STATUS' AND s.value = ANY(%s)
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND {ci_signature_sql}
               AND {moot_since_triage_sql}
               AND {recheck_due_sql}
               AND NOT EXISTS (SELECT 1 FROM ref_tags ht JOIN tags h ON h.tag_id = ht.tag_id
                                WHERE ht.ref_id = r.ref_id AND h.namespace IN ('OPEN', 'FLAG')
                                  AND h.value = 'hold:no-autoclose')
             ORDER BY r.ref_id DESC
             LIMIT %s
        """,
        (moot_pattern, statuses, moot_pattern, triage_pattern, limit),
    ).fetchall()


def plain_related_todos(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_ids: list[int],
    terminal_statuses: list[str],
    gripe_id: int | None,
    related_hold_sql: str,
) -> list[tuple[Any, ...]]:
    """Read live nonterminal todos without holding work or a fixes link."""
    return conn.execute(
        f"""
        SELECT t.ref_id FROM refs t
         WHERE t.ref_id = ANY(%s) AND t.kind = 'todo' AND t.retired_at IS NULL
           AND NOT EXISTS (SELECT 1 FROM ref_tags st
                             JOIN tags s ON s.tag_id = st.tag_id
                            WHERE st.ref_id = t.ref_id
                              AND s.namespace = 'STATUS'
                              AND s.value = ANY(%s))
           AND NOT {related_hold_sql}
           AND NOT EXISTS (SELECT 1 FROM links fl
                            WHERE fl.src_ref_id = t.ref_id
                              AND fl.dst_ref_id = %s
                              AND fl.relation = 'fixes')
         ORDER BY t.ref_id
        """,
        (ref_ids, terminal_statuses, gripe_id),
    ).fetchall()


def dispatchable_gripes(
    conn: Connection[Any] | Cursor[Any],
    *,
    statuses: list[str],
    pending_all: bool,
    pending_signatures: list[str],
    fix_tags: list[str],
    min_age_minutes: int,
    trust_all: bool,
    agent_client_pattern: str,
    human_actor_pattern: str,
    ci_watch_principal: str,
    elsewhere_projects: list[str],
    unsupported_projects: bool,
    supported_projects: bool,
    project_skip_pattern: str,
    hold_tags: list[str],
    moot_pattern: str,
    triage_pattern: str,
    terminal_todo_statuses: list[str],
    limit: int,
    score_sql: str,
    waiver_sql: str,
    waiver_filter_sql: str,
    test_gripe_sql: str,
    ci_signature_sql: str,
    moot_since_triage_sql: str,
    terminal_sql: str,
    related_hold_sql: str,
) -> list[tuple[Any, ...]]:
    """Read gripe dispatch candidates, scores and waiver flags."""
    return conn.execute(
        f"""
            SELECT r.ref_id, r.title, {score_sql} AS score,
                   {waiver_sql} AS is_waiver
              FROM refs r
              JOIN ref_tags st ON st.ref_id = r.ref_id
              JOIN tags s ON s.tag_id = st.tag_id
                         AND s.namespace = 'STATUS' AND s.value = ANY(%s)
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND {waiver_filter_sql}
               AND NOT (COALESCE(({test_gripe_sql}), FALSE)
                        AND (%s OR r.meta->'ci'->>'sig' = ANY(%s)))
               AND ({waiver_sql} OR COALESCE((SELECT max(tt.created_at)
                               FROM ref_tags tt JOIN tags t ON t.tag_id = tt.tag_id
                              WHERE tt.ref_id = r.ref_id
                                AND ((t.namespace = 'STATUS' AND t.value = 'triaged')
                                     OR (t.namespace IN ('OPEN', 'FLAG')
                                         AND t.value = ANY(%s)))),
                            r.created_at) < now() - %s * interval '1 minute')
               AND (%s OR {waiver_sql} OR r.meta->'filed_by'->>'client' LIKE %s
                    OR r.meta->'filed_by'->>'actor' LIKE %s
                    OR (r.meta->'ci'->>'sig' IS NOT NULL
                        AND r.meta->'filed_by'->>'principal' = %s))
               AND EXISTS (SELECT 1 FROM ref_tags ft JOIN tags f ON f.tag_id = ft.tag_id
                            WHERE ft.ref_id = r.ref_id AND f.namespace IN ('OPEN', 'FLAG')
                              AND f.value = ANY(%s))
               AND EXISTS (SELECT 1 FROM ref_tags pt JOIN tags p ON p.tag_id = pt.tag_id
                            WHERE pt.ref_id = r.ref_id AND p.namespace IN ('OPEN', 'FLAG')
                              AND p.value LIKE 'project:%%'
                              AND substr(p.value, 9) = ANY(%s)) = %s
               AND (%s OR NOT EXISTS (
                    SELECT 1 FROM chunks c WHERE c.ref_id = r.ref_id
                      AND c.chunk_kind = 'gripe_comment' AND c.text LIKE %s))
               AND NOT EXISTS (SELECT 1 FROM ref_tags ht JOIN tags h ON h.tag_id = ht.tag_id
                                WHERE ht.ref_id = r.ref_id AND h.namespace IN ('OPEN', 'FLAG')
                                  AND h.value = ANY(%s))
               -- gr759153: a moot drop the tick could not resolve stamps
               -- meta.dispatch_cooldown_until — out of candidates until it
               -- lapses (a malformed stamp fails open toward dispatch).
               AND CASE
                    WHEN r.meta->>'dispatch_cooldown_until'
                         ~ '^[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T[0-9]{{2}}:[0-9]{{2}}(:[0-9]{{2}}([.][0-9]+)?)?Z$'
                     AND pg_input_is_valid(r.meta->>'dispatch_cooldown_until', 'timestamptz')
                    THEN (r.meta->>'dispatch_cooldown_until')::timestamptz <= now()
                    ELSE TRUE
               END
               -- gr759153: a CI-signature gripe whose own chain already ended
               -- moot, with no triage or status change since, is not re-minted.
               AND NOT ({ci_signature_sql} AND {moot_since_triage_sql})
               AND NOT EXISTS (SELECT 1 FROM links bl JOIN refs bt ON bt.ref_id = bl.dst_ref_id
                                WHERE bl.src_ref_id = r.ref_id AND bl.relation = 'blocked-by'
                                  AND bt.retired_at IS NULL
                                  AND COALESCE((SELECT t.value FROM ref_tags rt
                                                        JOIN tags t ON t.tag_id = rt.tag_id
                                                 WHERE rt.ref_id = bt.ref_id
                                                   AND t.namespace = 'STATUS' LIMIT 1),
                                               'open') NOT IN {terminal_sql})
               -- gr761574: only work in flight holds the gripe out — a live
               -- todo linked ``fixes`` it, or one related-to it that is a
               -- plan root, an open ask, a hand build (a live
               -- ``claimed-by:`` lease or STATUS:doing; fleet-wave claims
               -- the todo, never the gripe) or a todo-factory build
               -- (``factory:build``). A plain related-to pointer does not.
               AND NOT EXISTS (SELECT 1 FROM links l JOIN refs t ON t.ref_id = l.src_ref_id
                                WHERE l.dst_ref_id = r.ref_id
                                  AND t.kind = 'todo' AND t.retired_at IS NULL
                                  AND (l.relation = 'fixes'
                                       OR (l.relation = 'related-to'
                                           AND {related_hold_sql}))
                                  AND NOT EXISTS (SELECT 1 FROM ref_tags lt
                                                    JOIN tags ls ON ls.tag_id = lt.tag_id
                                                   WHERE lt.ref_id = t.ref_id
                                                     AND ls.namespace = 'STATUS'
                                                     AND ls.value = ANY(%s)))
             ORDER BY {waiver_sql} DESC, {score_sql} DESC,
                      r.created_at, r.ref_id
             LIMIT %s
        """,
        (
            statuses,
            pending_all,
            pending_signatures,
            fix_tags,
            min_age_minutes,
            trust_all,
            agent_client_pattern,
            human_actor_pattern,
            ci_watch_principal,
            fix_tags,
            elsewhere_projects,
            unsupported_projects,
            supported_projects,
            project_skip_pattern,
            hold_tags,
            moot_pattern,
            triage_pattern,
            terminal_todo_statuses,
            limit,
        ),
    ).fetchall()


def embedded_records_missing_parents(
    conn: Connection[Any] | Cursor[Any],
    *,
    claim_minutes: int,
    flood_tag: str,
    chunk_kind: str,
    limit: int,
    kind_sql: str,
    fence_sql: str,
) -> list[tuple[Any, ...]]:
    """Read embedded records eligible for duplicate-parent claims."""
    eligible = f"""
            SELECT r.ref_id FROM refs r
             WHERE ({kind_sql}) AND r.retired_at IS NULL
               AND {fence_sql}
               AND NOT (r.meta ? 'dup_parents')
               AND (r.meta->'pipeline'->>'claimed_at' IS NULL
                    OR (r.meta->'pipeline'->>'claimed_at')::timestamptz
                       < now() - %s * interval '1 minute')
               AND NOT EXISTS (
                     -- Processed set is non-terminal only (ruling:
                     -- done/wontfix gripes get no parents pass, same
                     -- boundary as the candidate set).
                     SELECT 1 FROM ref_tags rt
                       JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'STATUS'
                        AND t.value IN ('done', 'wontfix'))
               AND (r.created_at <= now() - interval '1 hour'
                    OR NOT EXISTS (
                     SELECT 1 FROM ref_tags rt
                       JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.value = %s
                        AND t.namespace IN ('OPEN', 'FLAG')))
               AND EXISTS (
                     -- The e.is_default join keeps eligibility in
                     -- lockstep with _gripe_vector: a gripe embedded
                     -- only under a non-default embedder would claim,
                     -- fetch NULL and churn forever otherwise.
                     SELECT 1 FROM chunks ch
                       JOIN chunk_embeddings ce
                         ON ce.chunk_id = ch.chunk_id
                        AND ce.status = 'ok'
                       JOIN embedders e
                         ON e.name = ce.embedder AND e.is_default
                      WHERE ch.ref_id = r.ref_id
                        AND ch.chunk_kind = %s
                        AND ch.retired_at IS NULL)
    """
    return conn.execute(
        eligible + "ORDER BY r.ref_id LIMIT %s",
        (claim_minutes, flood_tag, chunk_kind, limit),
    ).fetchall()


def older_unfolded_asks(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_id: int,
    ask_open_sql: str,
    fence_sql: str,
) -> list[tuple[Any, ...]]:
    """Read older open asks without ask-folded metadata."""
    return conn.execute(
        f"""
        SELECT r.ref_id FROM refs r
         WHERE r.ref_id < %s AND r.retired_at IS NULL AND {ask_open_sql}
           AND NOT (r.meta ? 'ask_folded')
           AND {fence_sql}
        """,
        (ref_id,),
    ).fetchall()


def landed_sources_without_close_note(
    conn: Connection[Any] | Cursor[Any],
    *,
    pending_sha: str,
    source_todo_key: str,
    terminal_statuses: list[str],
    done_head: str,
    done_mid: str,
    done_tail: str,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read landed sources whose gate completed without a matching close note."""
    return conn.execute(
        """
            SELECT root.ref_id, g.ref_id, g.meta->'gate'->'args'->>'sha'
              FROM refs root
              JOIN refs g ON g.kind = 'todo' AND g.retired_at IS NULL
               AND g.meta->'gate'->>'kind' = 'sha-in-prod'
               AND g.meta->'gate'->'args'->>'sha' <> %s
              JOIN refs s ON s.kind = 'todo' AND s.retired_at IS NULL
               AND s.ref_id::text = root.meta->>%s
             WHERE root.kind = 'todo' AND root.retired_at IS NULL
               AND root.meta ? %s
               AND EXISTS (SELECT 1 FROM ref_tags gt JOIN tags t USING (tag_id)
                            WHERE gt.ref_id = g.ref_id AND t.namespace = 'OPEN'
                              AND t.value = 'plan:' || root.ref_id)
               AND EXISTS (SELECT 1 FROM ref_tags gt JOIN tags t USING (tag_id)
                            WHERE gt.ref_id = g.ref_id AND t.namespace = 'STATUS'
                              AND t.value = 'done')
               AND NOT EXISTS (SELECT 1 FROM ref_tags st JOIN tags t USING (tag_id)
                                WHERE st.ref_id = s.ref_id AND t.namespace = 'STATUS'
                                  AND t.value = ANY(%s))
               AND EXISTS (SELECT 1 FROM chunks c
                            WHERE c.ref_id = s.ref_id
                              AND c.chunk_kind = 'todo_comment'
                              AND c.retired_at IS NULL
                              AND lower(c.text) LIKE 'landed: '
                                  || lower(left(g.meta->'gate'->'args'->>'sha', 9))
                                  || '%%')
               AND NOT EXISTS (SELECT 1 FROM chunks d
                                WHERE d.ref_id = s.ref_id
                                  AND d.chunk_kind = 'todo_comment'
                                  AND d.retired_at IS NULL
                                  AND d.text = %s
                                      || lower(left(g.meta->'gate'->'args'->>'sha', 9))
                                      || %s || root.ref_id || %s)
             ORDER BY root.ref_id
             LIMIT %s
            """,
        (
            pending_sha,
            source_todo_key,
            source_todo_key,
            terminal_statuses,
            done_head,
            done_mid,
            done_tail,
            limit,
        ),
    ).fetchall()


def nonterminal_split_sources(
    conn: Connection[Any] | Cursor[Any],
    *,
    split_key: str,
    parent_tag: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read nonterminal todos carrying split metadata or a parent tag."""
    return conn.execute(
        """
            SELECT s.ref_id FROM refs s
             WHERE s.kind = 'todo' AND s.retired_at IS NULL
               AND (s.meta ? %(key)s
                    OR EXISTS (SELECT 1 FROM ref_tags pt JOIN tags t USING (tag_id)
                                WHERE pt.ref_id = s.ref_id
                                  AND t.namespace = 'OPEN'
                                  AND t.value = %(parent)s))
               AND NOT EXISTS (SELECT 1 FROM ref_tags st JOIN tags t USING (tag_id)
                                WHERE st.ref_id = s.ref_id
                                  AND t.namespace = 'STATUS'
                                  AND t.value = ANY(%(terminal)s))
             ORDER BY s.ref_id
            """,
        {"key": split_key, "parent": parent_tag, "terminal": terminal_statuses},
    ).fetchall()


def live_todos_with_open_tag(
    conn: Connection[Any] | Cursor[Any], *, tag: str
) -> list[tuple[Any, ...]]:
    """Read live todos carrying the supplied open tag in id order."""
    return conn.execute(
        """
            SELECT r.ref_id FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t USING (tag_id)
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value = %s
             ORDER BY r.ref_id
            """,
        (tag,),
    ).fetchall()


def routed_coordinator_terminal_asks(
    conn: Connection[Any] | Cursor[Any],
    *,
    terminal_statuses: list[str],
    coordinator_tag: str,
    routed_tag: str,
    terminal_tags: list[str],
) -> list[tuple[Any, ...]]:
    """Read unresolved routed coordinator asks carrying terminal need tags."""
    return conn.execute(
        """
            SELECT r.ref_id FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.resolved_at IS NULL
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open') <> ALL(%s)
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                      AND t.value = %s)
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                      AND t.value = %s)
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                      AND t.value = ANY(%s))
             ORDER BY r.ref_id
            """,
        (terminal_statuses, coordinator_tag, routed_tag, terminal_tags),
    ).fetchall()


def live_plan_tag_values(conn: Connection[Any] | Cursor[Any]) -> list[tuple[Any, ...]]:
    """Read distinct plan tag values on live todos."""
    return conn.execute(
        """
        SELECT DISTINCT t.value
          FROM ref_tags rt JOIN tags t USING (tag_id)
          JOIN refs r ON r.ref_id = rt.ref_id
         WHERE t.namespace = 'OPEN' AND t.value LIKE 'plan:%%'
           AND r.kind = 'todo' AND r.retired_at IS NULL
        """
    ).fetchall()


def scheduled_dispatch_todo(
    conn: Connection[Any] | Cursor[Any], *, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read the first live nonterminal scheduled plan dispatcher todo."""
    return conn.execute(
        """
            SELECT r.ref_id FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = 'plan_dispatch'
               AND r.meta ? 'schedule'
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open') <> ALL(%s)
             ORDER BY r.ref_id LIMIT 1
            """,
        (terminal_statuses,),
    ).fetchall()


def open_rescued_todos(conn: Connection[Any] | Cursor[Any]) -> list[tuple[Any, ...]]:
    """Read each open rescued todo's first rescue tag and timestamp."""
    return conn.execute(
        """
            SELECT DISTINCT ON (r.ref_id) r.ref_id, t.value, rt.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
               AND NOT (r.meta ? 'rescue_for')
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs
                        JOIN tags s ON s.tag_id = rs.tag_id
                       WHERE rs.ref_id = r.ref_id AND s.namespace = 'STATUS'
                       LIMIT 1),
                     'open') IN ('open', 'doing')
             ORDER BY r.ref_id, rt.created_at
            """
    ).fetchall()


def rescued_gripe_ids(conn: Connection[Any] | Cursor[Any]) -> list[tuple[Any, ...]]:
    """Read live gripe ids carrying a rescue tag in id order."""
    return conn.execute(
        """
            SELECT r.ref_id FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'gripe' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
             ORDER BY r.ref_id
            """
    ).fetchall()


def terminal_rescued_todos_with_open_asks(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_id: int | None,
    terminal_statuses: list[str],
    blocker_terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read terminal rescued todos and their open rescue ask ids."""
    return conn.execute(
        """
            SELECT DISTINCT ON (r.ref_id) r.ref_id, t.value,
                   array_agg(DISTINCT b.ref_id ORDER BY b.ref_id)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
              JOIN links l ON l.src_ref_id = r.ref_id AND l.relation = 'blocked-by'
              JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.ref_id = COALESCE(%s, r.ref_id)
               AND t.namespace = 'OPEN' AND t.value LIKE 'rescue:%%'
               AND NOT (r.meta ? 'rescue_for')
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs
                        JOIN tags s ON s.tag_id = rs.tag_id
                       WHERE rs.ref_id = r.ref_id AND s.namespace = 'STATUS'
                       LIMIT 1),
                     'open') = ANY(%s)
               AND b.kind = 'todo' AND b.retired_at IS NULL
               AND l.src_chunk_id IS NULL AND l.dst_chunk_id IS NULL
               AND b.meta->'ask'->>'blocks' = 'td' || r.ref_id
               AND (b.meta ? 'rescue_cls'
                    OR starts_with(b.title, 'td' || r.ref_id || ': in rescue ('))
               AND COALESCE(
                     (SELECT s.value FROM ref_tags rs JOIN tags s USING (tag_id)
                       WHERE rs.ref_id = b.ref_id AND s.namespace = 'STATUS' LIMIT 1),
                     'open') <> ALL(%s)
             GROUP BY r.ref_id, t.value
             ORDER BY r.ref_id, t.value
            """,
        (ref_id, terminal_statuses, blocker_terminal_statuses),
    ).fetchall()


def plan_root_candidates(conn: Connection[Any] | Cursor[Any]) -> list[tuple[Any, ...]]:
    """Read live plan-root candidates with metadata, status and root flags."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open'),
                   EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                        AND t.value = 'plan:' || r.ref_id
                   )
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND (EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                        AND t.value = 'plan:' || r.ref_id)
                    OR r.meta ?| array['gate','loop','generate','auto_close'])
            """
    ).fetchall()


def settled_plans_with_closed_review_targets(
    conn: Connection[Any] | Cursor[Any], *, source: str
) -> list[tuple[Any, ...]]:
    """Read settled plan roots with system-closed review targets."""
    return conn.execute(
        """
            SELECT DISTINCT root.ref_id, status.created_at
              FROM ref_tags status JOIN tags done USING (tag_id)
              JOIN refs root ON root.ref_id = status.ref_id
              JOIN tags p ON p.namespace = 'OPEN' AND p.value = 'plan:' || root.ref_id
              JOIN ref_tags member ON member.tag_id = p.tag_id
             WHERE done.namespace = 'STATUS' AND done.value = 'done'
               AND status.set_by = 'system' AND root.kind = 'todo'
               AND root.retired_at IS NULL
               AND EXISTS (
                   SELECT 1 FROM ref_events e WHERE e.ref_id = root.ref_id
                     AND e.source = %s AND e.event = 'status:done'
                     AND (
                         (e.payload->>'subtree_settled' = 'true' AND e.ts = status.created_at)
                         OR (e.payload IS NULL AND e.ts > status.created_at
                             AND e.ts < status.created_at + interval '1 second')
                     )
               )
               AND EXISTS (
                   SELECT 1 FROM ref_tags closed JOIN tags t USING (tag_id)
                   JOIN chunks c ON c.ref_id = closed.ref_id
                    WHERE closed.ref_id = member.ref_id AND closed.set_by = 'system'
                      AND t.namespace = 'STATUS' AND t.value = 'won''t-do'
                      AND c.chunk_kind = 'todo_comment'
                      AND c.text LIKE 'plan_dispatch: review target %%'
                      AND closed.created_at <= status.created_at
               )
             ORDER BY root.ref_id, status.created_at
            """,
        (source,),
    ).fetchall()


def pending_sha_gates(
    conn: Connection[Any] | Cursor[Any],
    *,
    todo_id: int,
    plan_tag: str,
    pending_sha: str,
) -> list[tuple[Any, ...]]:
    """Read live pending SHA gates in a plan and whether they depend on the todo."""
    return conn.execute(
        """
            SELECT r.ref_id,
                   EXISTS (SELECT 1 FROM links l
                            WHERE l.src_ref_id = r.ref_id AND l.dst_ref_id = %s
                              AND l.relation = 'blocked-by')
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t USING (tag_id)
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN' AND t.value = %s
               AND r.meta->'gate'->>'kind' = 'sha-in-prod'
               AND r.meta->'gate'->'args'->>'sha' = %s
             ORDER BY r.ref_id
            """,
        (todo_id, plan_tag, pending_sha),
    ).fetchall()


def plan_metadata_candidates(
    conn: Connection[Any] | Cursor[Any],
) -> list[tuple[Any, ...]]:
    """Read live todos with gate, loop, generator or auto-close metadata."""
    return conn.execute(
        """
        SELECT ref_id, meta FROM refs
         WHERE kind = 'todo' AND retired_at IS NULL
           AND meta ?| array['gate', 'loop', 'generate', 'auto_close']
        """
    ).fetchall()


def nonterminal_todo_ids(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_ids: list[int],
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read live nonterminal todo ids in id order."""
    return conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.ref_id = ANY(%s) AND r.kind = 'todo' AND r.retired_at IS NULL
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open'
               ) <> ALL(%s)
         ORDER BY r.ref_id
        """,
        (ref_ids, terminal_statuses),
    ).fetchall()


def terminal_todo_ids(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_ids: list[int],
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read live terminal todo ids in id order."""
    return conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.ref_id = ANY(%s) AND r.kind = 'todo' AND r.retired_at IS NULL
           AND COALESCE(
                 (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                 'open') = ANY(%s)
         ORDER BY r.ref_id
        """,
        (ref_ids, terminal_statuses),
    ).fetchall()


def build_todos_with_dispatch_state(
    conn: Connection[Any] | Cursor[Any],
    *,
    closing_sql: str,
    terminal_statuses: list[str],
    source_todo_key: str,
    minutes: int,
    tag: str,
    pending: str,
    done_head: str,
    done_mid: str,
    done_tail: str,
) -> list[tuple[Any, ...]]:
    """Read tagged live build todos with status, holds, chain and activity flags."""
    return conn.execute(
        f"""
    SELECT r.ref_id, r.title, r.prio, r.meta,
           (SELECT t.value FROM ref_tags st JOIN tags t USING (tag_id)
             WHERE st.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
           COALESCE((SELECT array_agg(t.value) FROM ref_tags ot JOIN tags t USING (tag_id)
                      WHERE ot.ref_id = r.ref_id AND t.namespace IN ('OPEN', 'FLAG')),
                    '{{}}'),
           EXISTS (SELECT 1 FROM refs c
                    WHERE c.parent_id = r.ref_id AND c.kind = 'todo'
                      AND c.retired_at IS NULL
                      AND NOT EXISTS (SELECT 1 FROM ref_tags ct JOIN tags t USING (tag_id)
                                       WHERE ct.ref_id = c.ref_id
                                         AND t.namespace = 'STATUS'
                                         AND t.value = ANY(%(terminal)s))),
           EXISTS (SELECT 1 FROM refs root
                    WHERE root.kind = 'todo' AND root.retired_at IS NULL
                      AND root.meta->>%(key)s = r.ref_id::text
                      AND EXISTS (SELECT 1 FROM ref_tags pt JOIN tags t USING (tag_id)
                                   WHERE pt.ref_id = root.ref_id
                                     AND t.namespace = 'OPEN'
                                     AND t.value = 'plan:' || root.ref_id)
                      AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                                       WHERE rt.ref_id = root.ref_id
                                         AND t.namespace = 'STATUS'
                                         AND t.value = ANY(%(terminal)s))),
           EXISTS (SELECT 1 FROM refs root
                    WHERE root.kind = 'todo' AND root.retired_at IS NULL
                      AND root.meta->>%(key)s = r.ref_id::text
                      AND {closing_sql}),
           COALESCE(greatest(
               r.updated_at,
               (SELECT max(tg.created_at) FROM ref_tags tg WHERE tg.ref_id = r.ref_id),
               (SELECT max(c.created_at) FROM chunks c
                 WHERE c.ref_id = r.ref_id AND c.retired_at IS NULL)
           ), r.created_at) < now() - %(minutes)s * interval '1 minute'
      FROM refs r
     WHERE r.kind = 'todo' AND r.retired_at IS NULL
       AND EXISTS (SELECT 1 FROM ref_tags ft JOIN tags t USING (tag_id)
                    WHERE ft.ref_id = r.ref_id AND t.namespace IN ('OPEN', 'FLAG')
                      AND t.value = %(tag)s)
     ORDER BY COALESCE(r.prio, 5), r.created_at, r.ref_id
""",
        {
            "terminal": terminal_statuses,
            "key": source_todo_key,
            "minutes": minutes,
            "tag": tag,
            "pending": pending,
            "done_head": done_head,
            "done_mid": done_mid,
            "done_tail": done_tail,
        },
    ).fetchall()


def answered_refusal_sources(
    conn: Connection[Any] | Cursor[Any],
    *,
    refusal_key: str,
    source: int | None,
    applied_key: str,
    needs_tag: str,
    build_tag: str,
    terminal_statuses: list[str],
    grace_minutes: int,
) -> list[tuple[Any, ...]]:
    """Read open sources with a terminal, unapplied newest refusal ask past grace."""
    return conn.execute(
        """
        SELECT s.ref_id, a.ref_id
          FROM refs s
          JOIN LATERAL (
              SELECT x.ref_id, x.meta, x.created_at FROM refs x
               WHERE x.kind = 'todo' AND x.retired_at IS NULL
                 AND x.parent_id = s.ref_id AND x.meta ? %(rk)s
               ORDER BY x.ref_id DESC LIMIT 1) a ON TRUE
         WHERE s.kind = 'todo' AND s.retired_at IS NULL
           AND (%(source)s::bigint IS NULL OR s.ref_id = %(source)s)
           AND NOT (a.meta ? %(applied)s)
           AND a.meta->%(rk)s::text->>'source' = s.ref_id::text
           AND EXISTS (SELECT 1 FROM ref_tags nt JOIN tags t USING (tag_id)
                        WHERE nt.ref_id = s.ref_id
                          AND t.namespace IN ('OPEN', 'FLAG')
                          AND t.value = %(needs)s AND nt.created_at <= a.created_at)
           AND EXISTS (SELECT 1 FROM ref_tags st JOIN tags t USING (tag_id)
                        WHERE st.ref_id = s.ref_id AND t.namespace = 'STATUS'
                          AND t.value = 'open' AND st.created_at <= a.created_at)
           AND EXISTS (SELECT 1 FROM ref_tags ft JOIN tags t USING (tag_id)
                        WHERE ft.ref_id = s.ref_id
                          AND t.namespace IN ('OPEN', 'FLAG')
                          AND t.value = %(build)s AND ft.created_at <= a.created_at)
           AND EXISTS (SELECT 1 FROM ref_tags ast JOIN tags t USING (tag_id)
                        WHERE ast.ref_id = a.ref_id AND t.namespace = 'STATUS'
                          AND t.value = ANY(%(terminal)s)
                          AND ast.created_at
                              < now() - %(grace)s * interval '1 minute')
         ORDER BY s.ref_id
        """,
        {
            "rk": refusal_key,
            "source": source,
            "applied": applied_key,
            "needs": needs_tag,
            "build": build_tag,
            "terminal": terminal_statuses,
            "grace": grace_minutes,
        },
    ).fetchall()


def ended_todo_chain_roots(
    conn: Connection[Any] | Cursor[Any],
    *,
    source_todo_key: str,
    released_key: str,
    root: int | None,
    build_tag: str,
    needs_tag: str,
    refusal_key: str,
    terminal_statuses: list[str],
    closing_sql: str,
    pending: str,
    done_head: str,
    done_mid: str,
    done_tail: str,
) -> list[tuple[Any, ...]]:
    """Read terminal chain roots whose still-open sources can be released."""
    return conn.execute(
        f"""
        SELECT root.ref_id, s.ref_id, rs.value
          FROM refs root
          JOIN refs s ON s.kind = 'todo' AND s.retired_at IS NULL
           AND s.ref_id::text = root.meta->>%(key)s
          JOIN LATERAL (
              SELECT t.value, rt.created_at
                FROM ref_tags rt JOIN tags t USING (tag_id)
               WHERE rt.ref_id = root.ref_id AND t.namespace = 'STATUS'
                 AND t.value = ANY(%(terminal)s)
               ORDER BY rt.created_at DESC LIMIT 1) rs ON TRUE
         WHERE root.kind = 'todo' AND root.retired_at IS NULL
           AND (%(root)s::bigint IS NULL OR root.ref_id = %(root)s)
           AND root.meta ? %(key)s AND NOT (root.meta ? %(released)s)
           AND EXISTS (SELECT 1 FROM ref_tags st JOIN tags t USING (tag_id)
                        WHERE st.ref_id = s.ref_id AND t.namespace = 'STATUS'
                          AND t.value = 'open' AND st.created_at < rs.created_at)
           AND EXISTS (SELECT 1 FROM ref_tags ft JOIN tags t USING (tag_id)
                        WHERE ft.ref_id = s.ref_id
                          AND t.namespace IN ('OPEN', 'FLAG')
                          AND t.value = %(build)s
                          AND ft.created_at < rs.created_at)
           AND NOT EXISTS (SELECT 1 FROM ref_tags nt JOIN tags t USING (tag_id)
                            WHERE nt.ref_id = s.ref_id
                              AND t.namespace IN ('OPEN', 'FLAG')
                              AND t.value = %(needs)s)
           AND NOT EXISTS (SELECT 1 FROM refs a
                            WHERE a.kind = 'todo' AND a.meta ? %(rk)s
                              AND a.meta->%(rk)s::text->>'root' = root.ref_id::text)
           AND NOT EXISTS (SELECT 1 FROM refs live
                            WHERE live.kind = 'todo' AND live.retired_at IS NULL
                              AND live.meta->>%(key)s = s.ref_id::text
                              AND NOT EXISTS (SELECT 1 FROM ref_tags lt
                                                JOIN tags t USING (tag_id)
                                               WHERE lt.ref_id = live.ref_id
                                                 AND t.namespace = 'STATUS'
                                                 AND t.value = ANY(%(terminal)s)))
           AND NOT EXISTS (SELECT 1 FROM chunks d
                            WHERE d.ref_id = s.ref_id
                              AND d.chunk_kind = 'todo_comment'
                              AND d.retired_at IS NULL
                              AND d.text LIKE %(done_head)s || '%%'
                                  || %(done_mid)s || root.ref_id || %(done_tail)s)
           AND NOT {closing_sql}
         ORDER BY root.ref_id
        """,
        {
            "key": source_todo_key,
            "released": released_key,
            "root": root,
            "build": build_tag,
            "needs": needs_tag,
            "rk": refusal_key,
            "terminal": terminal_statuses,
            "pending": pending,
            "done_head": done_head,
            "done_mid": done_mid,
            "done_tail": done_tail,
        },
    ).fetchall()


def parked_todo_ids(
    conn: Connection[Any] | Cursor[Any], *, terminal_statuses: list[str], limit: int
) -> list[tuple[Any, ...]]:
    """Read nonterminal todos parked by child failures without a final latch."""
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value LIKE 'child-failed:%%'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             ORDER BY r.ref_id
             LIMIT %s
            """,
        (terminal_statuses, limit),
    ).fetchall()


def engine_mismatch_latched_todo_ids(
    conn: Connection[Any] | Cursor[Any],
    *,
    engine_version: str,
    terminal_statuses: list[str],
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read final-latched todos whose recorded failure engine differs."""
    return conn.execute(
        """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND r.meta ? 'parked_engine_version'
               AND r.meta->>'parked_engine_version' <> %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             ORDER BY r.ref_id
             LIMIT %s
            """,
        (engine_version, terminal_statuses, limit),
    ).fetchall()


def orphan_todos(
    conn: Connection[Any] | Cursor[Any],
    *,
    todo_root_sql: str,
    direction_todo_sql: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read nonterminal todos outside strategic and recurring roots."""
    return conn.execute(
        f"""
            WITH RECURSIVE walk(ref_id, parent_id, root_id) AS (
                SELECT ref_id, parent_id, ref_id
                  FROM refs
                 WHERE kind = 'todo' AND retired_at IS NULL
                UNION ALL
                SELECT w.ref_id, r.parent_id, r.ref_id
                  FROM walk w
                  JOIN refs r ON r.ref_id = w.parent_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
            ),
            roots AS (
                -- folder placement roles: the root is the topmost *todo* — a folder
                -- parent above it is placement, not tree membership.
                SELECT DISTINCT ON (w.ref_id) w.ref_id AS leaf_id,
                       w.root_id,
                       COALESCE((r.meta->>'rotation_root')::boolean, false) AS root_is_strategic,
                       ((r.meta ? 'schedule') OR (r.meta->>'builtin') IS NOT NULL)
                         AS root_is_recurring
                  FROM walk w
                  JOIN refs r ON r.ref_id = w.root_id
                 WHERE {todo_root_sql}
                 ORDER BY w.ref_id, w.root_id
            )
            SELECT r.ref_id, r.title, COUNT(*) OVER () AS total_count
              FROM refs r
              JOIN roots rt ON rt.leaf_id = r.ref_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rtg JOIN tags t ON t.tag_id = rtg.tag_id
                       WHERE rtg.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
               -- Root is not strategic
               AND NOT rt.root_is_strategic
               -- And not in a recurring subtree (root is not recurring either)
               AND NOT rt.root_is_recurring
               -- Rotation fence (retire-dossier): direction todos are a
               -- quest's attempt tree, not work — never orphans.
               AND NOT {direction_todo_sql}
               -- Backlog-spec placeholders (quest-rollup.md) mark where a
               -- spec lives under its quest; not strategic work.
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rtg JOIN tags t ON t.tag_id = rtg.tag_id
                      WHERE rtg.ref_id = rt.root_id AND t.namespace = 'OPEN'
                        AND t.value = 'backlog-spec')
             ORDER BY r.ref_id
             LIMIT 50
            """,
        (terminal_statuses,),
    ).fetchall()


def stale_claimed_todos(
    conn: Connection[Any] | Cursor[Any],
    *,
    direction_todo_sql: str,
    age: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read nonterminal todos with old claims outside direction trees."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, t.value AS claim, rt.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND t.value LIKE 'claimed-by:%%'
               AND rt.created_at < now() - %s::interval
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
               -- Rotation fence (retire-dossier): direction todos are a
               -- quest's attempt tree, not work — never claimed.
               AND NOT """
        + direction_todo_sql
        + """
             ORDER BY r.ref_id
             LIMIT 50
            """,
        (age, terminal_statuses),
    ).fetchall()


def long_waiting_records(
    conn: Connection[Any] | Cursor[Any],
    *,
    direction_todo_sql: str,
    secret_fence_sql: str,
    exempt: list[str],
    wait_age: str,
    wait_days: int,
    stale_age: str,
    stale_days: int,
    terminal: list[str],
    body_kind: str,
) -> list[tuple[Any, ...]]:
    """Read stale waits and blockers with their first body and handoff flag."""
    return conn.execute(
        f"""
            WITH wait_tags AS (
                SELECT rt.ref_id, t.value AS wait, rt.created_at AS since,
                       %(stale_days)s AS threshold
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE ((t.namespace = 'OPEN' AND t.value LIKE 'waiting-for:%%')
                        OR (t.namespace = 'STATUS' AND t.value IN ('blocked', 'parked')))
                   AND rt.created_at < now() - %(stale_age)s::interval
                UNION ALL
                SELECT r.ref_id, t.value, rt.created_at, %(wait_days)s
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  JOIN refs r ON r.ref_id = rt.ref_id
                 WHERE r.kind = 'todo'
                   AND t.namespace = 'OPEN' AND t.value LIKE 'waiting-for:%%'
                   AND t.value <> ALL(%(exempt)s::text[])
                   AND rt.created_at < now() - %(wait_age)s::interval
                   AND NOT {direction_todo_sql}
            ),
            old_links AS (
                SELECT src_ref_id AS waiter, dst_ref_id AS blocker, created_at
                  FROM links WHERE relation = 'blocked-by'
                   AND created_at < now() - %(stale_age)s::interval
                UNION ALL
                SELECT dst_ref_id, src_ref_id, created_at
                  FROM links WHERE relation = 'blocks'
                   AND created_at < now() - %(stale_age)s::interval
            ),
            waits AS (
                SELECT ref_id, wait, since, threshold FROM wait_tags
                UNION ALL
                SELECT l.waiter, 'dependency', l.created_at, %(stale_days)s
                  FROM old_links l JOIN refs b ON b.ref_id = l.blocker
                 WHERE b.retired_at IS NULL
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                          AND t.value = ANY(%(terminal)s)
                   )
            ),
            oldest AS (
                SELECT DISTINCT ON (ref_id) ref_id, wait, since, threshold
                  FROM waits ORDER BY ref_id, since, threshold DESC, wait
            ),
            active AS (
                SELECT w.*
                  FROM oldest w JOIN refs r ON r.ref_id = w.ref_id
                 WHERE r.retired_at IS NULL
                   AND {secret_fence_sql}
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                          AND t.value = ANY(%(terminal)s)
                   )
            ),
            surfaced AS (
                SELECT * FROM active WHERE threshold = %(stale_days)s
                UNION ALL
                (SELECT * FROM active WHERE threshold = %(wait_days)s
                  ORDER BY ref_id LIMIT 50)
            )
            SELECT r.ref_id, r.title, w.wait, w.since,
                   (SELECT c.text FROM chunks c
                     WHERE c.ref_id = r.ref_id
                       AND c.chunk_kind = %(body_kind)s
                       AND c.retired_at IS NULL
                     ORDER BY c.ord LIMIT 1) AS body,
                   EXISTS (SELECT 1 FROM ref_tags ht JOIN tags h ON h.tag_id = ht.tag_id
                            WHERE ht.ref_id = r.ref_id
                              AND h.value = 'session-handoff') AS is_handoff,
                   r.kind, w.threshold
              FROM surfaced w JOIN refs r ON r.ref_id = w.ref_id
             ORDER BY w.threshold DESC, r.ref_id
            """,
        {
            "exempt": exempt,
            "wait_age": wait_age,
            "wait_days": wait_days,
            "stale_age": stale_age,
            "stale_days": stale_days,
            "terminal": terminal,
            "body_kind": body_kind,
        },
    ).fetchall()


def stale_unreviewed_halted_todos(
    conn: Connection[Any] | Cursor[Any],
    *,
    direction_todo_sql: str,
    age: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read old unreviewed legacy halts without live todo children."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, min(rt.created_at),
                   string_agg(DISTINCT t.value, ', ' ORDER BY t.value)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND (t.value = 'halt' OR t.value LIKE 'halt:%%')
               AND rt.created_at < now() - %(age)s::interval
               AND (t.value = 'halt:agent-declared'
                    OR jsonb_typeof(r.meta->'halt') IS DISTINCT FROM 'object')
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags st JOIN tags status ON status.tag_id = st.tag_id
                    WHERE st.ref_id = r.ref_id AND status.namespace = 'STATUS'
                      AND status.value = ANY(%(terminal)s)
               )
               AND NOT EXISTS (
                   SELECT 1 FROM refs child
                    WHERE child.parent_id = r.ref_id AND child.kind = 'todo'
                      AND child.retired_at IS NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM ref_tags cst
                            JOIN tags cs ON cs.tag_id = cst.tag_id
                           WHERE cst.ref_id = child.ref_id AND cs.namespace = 'STATUS'
                             AND cs.value = ANY(%(terminal)s)
                      )
               )
               AND NOT EXISTS (
                   SELECT 1 FROM chunks rev
                    WHERE rev.ref_id = r.ref_id
                      AND rev.chunk_kind = 'todo_comment'
                      AND rev.retired_at IS NULL
                      AND rev.text LIKE 'triage:%%'
                      AND rev.created_at > (
                          SELECT max(ht.created_at)
                            FROM ref_tags ht
                            JOIN tags h ON h.tag_id = ht.tag_id
                           WHERE ht.ref_id = r.ref_id
                             AND h.namespace = 'OPEN'
                             AND (h.value = 'halt' OR h.value LIKE 'halt:%%')
                      )
               )
               AND NOT """
        + direction_todo_sql
        + """
             GROUP BY r.ref_id, r.title
             ORDER BY min(rt.created_at), r.ref_id
             LIMIT 50
            """,
        {"age": age, "terminal": terminal_statuses},
    ).fetchall()


def stuck_doable_todos(
    conn: Connection[Any] | Cursor[Any],
    *,
    exclusion_clause_sql: str,
    blocker_terminal_sql: str,
    direction_todo_sql: str,
    age: str,
) -> list[tuple[Any, ...]]:
    """Read old dispatchable leaves with no active exclusions or blockers."""
    return conn.execute(
        """
            SELECT r.ref_id, r.title, r.created_at, COUNT(*) OVER () AS total_count
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.created_at < now() - %s::interval
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) IN ('open', 'doing')
               -- Leaf (no children)
               AND NOT EXISTS (
                   SELECT 1 FROM refs c
                    WHERE c.parent_id = r.ref_id
                      AND c.retired_at IS NULL
               )
               -- Dispatch-candidacy gate — mirrors dispatch.py::
               -- _candidate_parent_ids' first eligibility check.
               AND (
                   r.meta ? 'executor'
                   OR r.meta ? 'llm_tier'
                   OR EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id
                          AND t.namespace = 'OPEN' AND t.value LIKE 'executor:%%'
                   )
               )
               -- Not a recurring root
               AND NOT (r.meta ? 'schedule')
               -- None of the shared doable-exclusion tags (the clause
               -- includes live claimed-by leases; an EXPIRED claim no
               -- longer shields the leaf — a dead claimer's work is
               -- exactly what this sweep should surface)
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'OPEN'
                      AND """
        + exclusion_clause_sql
        + """
               )
               -- Not blocked
               AND NOT EXISTS (
                   SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
                    WHERE l.src_ref_id = r.ref_id
                      AND l.relation = 'blocked-by'
                      AND b.retired_at IS NULL
                      AND COALESCE(
                            (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                              WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                            'open'
                          ) NOT IN """
        + blocker_terminal_sql
        + """
               )
               -- Rotation fence (retire-dossier): direction todos are a
               -- quest's attempt tree — never dispatch candidates.
               AND NOT """
        + direction_todo_sql
        + """
             ORDER BY r.ref_id
             LIMIT 50
            """,
        (age,),
    ).fetchall()


def eligible_recurring_todo_ids(
    conn: Connection[Any] | Cursor[Any],
    *,
    is_one_shot_sql: str,
    one_shot_ineligible_statuses_sql: str,
    cron_ineligible_statuses_sql: str,
    excluded_builtin: str,
    limit: int,
) -> list[tuple[Any, ...]]:
    """Read recurring todo ids using the supplied schedule eligibility tests."""
    return conn.execute(
        f"""
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.meta ? 'schedule'
               AND (
                     CASE WHEN {is_one_shot_sql} THEN
                       COALESCE(
                             (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                               WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                             'open'
                           ) NOT IN {one_shot_ineligible_statuses_sql}
                     ELSE
                       COALESCE(
                             (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                               WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                             'open'
                           ) NOT IN {cron_ineligible_statuses_sql}
                     END
                   )
               AND COALESCE(r.meta->>'builtin', '') <> %s
             ORDER BY r.ref_id
             LIMIT %s
            """,
        (excluded_builtin, limit),
    ).fetchall()


def auto_check_todos(
    conn: Connection[Any] | Cursor[Any], *, open_statuses: list[str], limit: int
) -> list[tuple[Any, ...]]:
    """Read a random bounded set of todos with open automatic checks."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta->'auto_check'
              FROM refs r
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
             ORDER BY random()
             LIMIT %s
            """,
        (open_statuses, limit),
    ).fetchall()


def open_alert_fingerprints(
    conn: Connection[Any] | Cursor[Any], *, source: str, fingerprint_pattern: str
) -> list[tuple[Any, ...]]:
    """Read unresolved live alert fingerprints matching a source and pattern."""
    return conn.execute(
        "SELECT fingerprint FROM refs WHERE kind = 'alert' "
        "AND retired_at IS NULL AND resolved_at IS NULL "
        "AND alert_source = %s AND fingerprint LIKE %s",
        (source, fingerprint_pattern),
    ).fetchall()


def unfinished_agentlog_holders(
    conn: Connection[Any] | Cursor[Any], *, min_age_s: float
) -> list[tuple[Any, ...]]:
    """Read unfinished live agentlog holder identities older than the age floor."""
    return conn.execute(
        "SELECT ref_id, meta -> 'worker' ->> 'boot_id', "
        "       meta -> 'worker' ->> 'host', meta -> 'worker' ->> 'process', "
        "       EXTRACT(EPOCH FROM (now() - created_at)) "
        "  FROM refs "
        " WHERE kind = 'agentlog' AND retired_at IS NULL "
        "   AND meta ? 'worker' AND NOT meta ? 'ended_at' "
        "   AND created_at < now() - make_interval(secs => %s)",
        (min_age_s,),
    ).fetchall()
