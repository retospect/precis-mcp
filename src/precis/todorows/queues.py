"""Queues SQL on the caller's connection or cursor."""

from __future__ import annotations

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
