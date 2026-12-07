"""Tree SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


def ancestors_with_facets(
    conn: Connection[Any] | Cursor[Any],
    *,
    refs_visibility_sql: str,
    r_visibility_sql: str,
    ref_id: int,
) -> list[tuple[Any, ...]]:
    """Read a visible ancestor chain with titles, depths and authority facets."""
    return conn.execute(
        f"""
            WITH RECURSIVE chain(ref_id, parent_id, title, depth) AS (
                SELECT ref_id, parent_id, title, 0
                  FROM refs WHERE ref_id = %s AND retired_at IS NULL
                    AND {refs_visibility_sql}
                UNION ALL
                SELECT r.ref_id, r.parent_id, r.title, c.depth + 1
                  FROM refs r
                  JOIN chain c ON r.ref_id = c.parent_id
                 WHERE r.retired_at IS NULL
                   AND {r_visibility_sql}
            )
            SELECT c.ref_id, c.title, c.depth,
                   COALESCE((rf.meta->>'rotation_root')::boolean, false),
                   COALESCE((rf.meta->>'worker_mintable')::boolean, true),
                   (rf.meta ? 'schedule')
              FROM chain c
              JOIN refs rf ON rf.ref_id = c.ref_id
             ORDER BY c.depth DESC
            """,
        (ref_id,),
    ).fetchall()


def strategic_roots_with_open_leaves(
    conn: Connection[Any] | Cursor[Any],
    *,
    r_visibility_sql: str,
    root_r_sql: str,
    c_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Read unpaused strategic roots containing at least one open leaf."""
    return conn.execute(f"""
            WITH RECURSIVE
              strat AS (
                SELECT r.ref_id
                  FROM refs r
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {r_visibility_sql}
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
            SELECT DISTINCT st.strategic_id
              FROM subtree st
              JOIN refs r ON r.ref_id = st.ref_id
             WHERE NOT EXISTS (
                 SELECT 1 FROM refs c
                  WHERE c.parent_id = r.ref_id
                    AND c.retired_at IS NULL
                    AND {c_visibility_sql}
             )
               AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt
                   JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS'
                    AND t.value IN ('done', 'won''t-do')
             )
            """).fetchall()


def tactical_leaf_counts(
    conn: Connection[Any] | Cursor[Any],
    *,
    t_visibility_sql: str,
    s_visibility_sql: str,
    root_s_sql: str,
    r_visibility_sql: str,
    c_visibility_sql: str,
) -> list[tuple[Any, ...]]:
    """Count open and total leaves under each strategic root's tactical children."""
    return conn.execute(f"""
            WITH RECURSIVE
              tac AS (
                SELECT t.ref_id AS tactical_id, t.title AS tactical_title,
                       t.parent_id AS strategic_id
                  FROM refs t
                 WHERE t.kind = 'todo' AND t.retired_at IS NULL
                   AND {t_visibility_sql}
                   AND EXISTS (
                       SELECT 1 FROM refs s
                        WHERE s.ref_id = t.parent_id
                          AND s.kind = 'todo' AND s.retired_at IS NULL
                          AND {s_visibility_sql}
                          AND {root_s_sql}
                          AND COALESCE((s.meta->>'rotation_root')::boolean, false)
                   )
              ),
              tac_subtree AS (
                SELECT tac.tactical_id, tac.tactical_id AS desc_id FROM tac
                UNION ALL
                SELECT ts.tactical_id, r.ref_id
                  FROM tac_subtree ts
                  JOIN refs r ON r.parent_id = ts.desc_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND {r_visibility_sql}
              ),
              leaves AS (
                SELECT ts.tactical_id, ts.desc_id AS leaf_id,
                       COALESCE(
                         (SELECT t.value FROM ref_tags rt
                            JOIN tags t ON t.tag_id = rt.tag_id
                           WHERE rt.ref_id = ts.desc_id
                             AND t.namespace = 'STATUS'
                           LIMIT 1),
                         'open'
                       ) AS status
                  FROM tac_subtree ts
                 WHERE NOT EXISTS (
                     SELECT 1 FROM refs c
                      WHERE c.parent_id = ts.desc_id
                        AND c.kind = 'todo'
                        AND c.retired_at IS NULL
                        AND {c_visibility_sql}
                 )
              )
            SELECT s.ref_id AS strategic_id, s.title AS strategic_title,
                   tac.tactical_id, tac.tactical_title,
                   COUNT(l.leaf_id) FILTER (
                       WHERE l.status NOT IN ('done', 'won''t-do')
                   ) AS open_count,
                   COUNT(l.leaf_id) AS total_count
              FROM refs s
              LEFT JOIN tac ON tac.strategic_id = s.ref_id
              LEFT JOIN leaves l ON l.tactical_id = tac.tactical_id
             WHERE s.kind = 'todo' AND s.retired_at IS NULL
               AND {s_visibility_sql}
               AND {root_s_sql}
               AND COALESCE((s.meta->>'rotation_root')::boolean, false)
             GROUP BY s.ref_id, s.title, tac.tactical_id, tac.tactical_title
             ORDER BY s.ref_id, tac.tactical_id NULLS FIRST
            """).fetchall()


def rescue_signal_gripes(
    conn: Connection[Any] | Cursor[Any],
    *,
    l_src_ref_id_visibility_sql: str,
    g_visibility_sql: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read related live rescue-signal gripes in target-id order."""
    return conn.execute(
        f"""
            SELECT l.src_ref_id, l.dst_ref_id
              FROM links l
              JOIN refs g ON g.ref_id = l.dst_ref_id AND g.kind = 'gripe'
             WHERE l.src_ref_id = ANY(%s) AND l.relation = 'related-to'
               AND {l_src_ref_id_visibility_sql}
               AND g.retired_at IS NULL
               AND {g_visibility_sql}
               AND EXISTS (SELECT 1 FROM ref_tags rt
                             JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = g.ref_id AND t.namespace = 'OPEN'
                              AND t.value LIKE 'rescue-sig:%%')
             ORDER BY l.dst_ref_id
            """,
        (ref_ids,),
    ).fetchall()


def open_subtree_count(
    conn: Connection[Any] | Cursor[Any], *, c_visibility_sql: str, ref_id: int
) -> tuple[Any, ...] | None:
    """Count nonterminal todos in a visible subtree."""
    return conn.execute(
        f"""
                WITH RECURSIVE sub(ref_id) AS (
                    SELECT %s::bigint
                    UNION ALL
                    SELECT c.ref_id FROM refs c
                      JOIN sub ON c.parent_id = sub.ref_id
                     WHERE c.retired_at IS NULL
                       AND {c_visibility_sql}
                )
                SELECT count(*)
                  FROM sub s
                  JOIN refs r ON r.ref_id = s.ref_id AND r.kind = 'todo'
                 WHERE NOT EXISTS (
                    SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = s.ref_id
                       AND t.namespace = 'STATUS'
                       AND t.value IN ('done', 'won''t-do')
                 )
                """,
        (ref_id,),
    ).fetchone()


def subtree_membership_sql(*, p_visibility_sql: str) -> str:
    """Build an ancestor-membership predicate for alias r and an id array."""
    return (
        "AND EXISTS ("
        "  WITH RECURSIVE up(ref_id, parent_id) AS ("
        "    SELECT ref_id, parent_id FROM refs WHERE ref_id = r.ref_id"
        "    UNION ALL"
        "    SELECT p.ref_id, p.parent_id FROM refs p"
        "      JOIN up ON p.ref_id = up.parent_id"
        f"    WHERE {p_visibility_sql}"
        "  )"
        "  SELECT 1 FROM up WHERE ref_id = ANY(%s)"
        ")"
    )


def ancestor_match(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int, child_id: int
) -> tuple[Any, ...] | None:
    """Read one marker when the child id occurs in the parent's ancestor chain."""
    return conn.execute(
        """
            WITH RECURSIVE ancestors AS (
                SELECT ref_id, parent_id FROM refs WHERE ref_id = %s
                UNION ALL
                SELECT r.ref_id, r.parent_id
                  FROM refs r
                  JOIN ancestors a ON r.ref_id = a.parent_id
            )
            SELECT 1 FROM ancestors WHERE ref_id = %s LIMIT 1
            """,
        (parent_id, child_id),
    ).fetchone()


def subtree_height(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read the maximum depth of a live subtree."""
    return conn.execute(
        """
            WITH RECURSIVE sub(ref_id, lvl) AS (
                SELECT ref_id, 0
                  FROM refs WHERE ref_id = %s AND retired_at IS NULL
                UNION ALL
                SELECT r.ref_id, s.lvl + 1
                  FROM refs r
                  JOIN sub s ON r.parent_id = s.ref_id
                 WHERE r.retired_at IS NULL
            )
            SELECT max(lvl) FROM sub
            """,
        (ref_id,),
    ).fetchone()


def todo_depth(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read the depth reached by walking only todo parents."""
    return conn.execute(
        """
            WITH RECURSIVE walk(ref_id, parent_id, lvl) AS (
                SELECT ref_id, parent_id, 0
                  FROM refs WHERE ref_id = %s
                UNION ALL
                SELECT r.ref_id, r.parent_id, w.lvl + 1
                  FROM refs r
                  JOIN walk w ON r.ref_id = w.parent_id
                 WHERE r.kind = 'todo'
            )
            SELECT max(lvl) FROM walk
            """,
        (ref_id,),
    ).fetchone()


def open_and_total_children(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Count open and total live todo children."""
    return conn.execute(
        """
            SELECT count(*) FILTER (WHERE c.kind = 'todo' AND c.retired_at IS NULL
                                     AND COALESCE(
                                       (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                                         WHERE rt.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                                       'open'
                                     ) NOT IN ('done', 'won''t-do')) AS open_kids,
                   count(*) FILTER (WHERE c.kind = 'todo' AND c.retired_at IS NULL) AS total_kids
              FROM refs c WHERE c.parent_id = %s
            """,
        (ref_id,),
    ).fetchone()


def linked_output(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read one marker for a linked live memory or draft-chunk output."""
    return conn.execute(
        """
            SELECT 1
              FROM (
                  SELECT dst_ref_id AS output_ref, dst_chunk_id AS output_chunk
                    FROM links WHERE src_ref_id = %s AND relation = 'derived-into'
                  UNION ALL
                  SELECT src_ref_id, src_chunk_id
                    FROM links WHERE dst_ref_id = %s AND relation = 'derived-from'
              ) outputs
              JOIN refs r ON r.ref_id = outputs.output_ref
             WHERE r.retired_at IS NULL
               AND (r.kind = 'memory'
                    OR (r.kind = 'draft' AND outputs.output_chunk IS NOT NULL))
             LIMIT 1
            """,
        (ref_id, ref_id),
    ).fetchone()


def ancestor_ids(
    conn: Connection[Any] | Cursor[Any],
    *,
    refs_visibility_sql: str,
    r_visibility_sql: str,
    ref_id: int,
    max_hops: int,
) -> list[tuple[Any, ...]]:
    """Read visible ancestor ids nearest first, bounded by the supplied depth."""
    return conn.execute(
        f"""
            WITH RECURSIVE chain AS (
                SELECT ref_id, parent_id, 0 AS depth FROM refs
                 WHERE ref_id = %s AND retired_at IS NULL
                   AND {refs_visibility_sql}
                UNION ALL
                SELECT r.ref_id, r.parent_id, c.depth + 1 FROM refs r
                  JOIN chain c ON r.ref_id = c.parent_id
                 WHERE r.retired_at IS NULL AND c.depth < %s
                   AND {r_visibility_sql}
            )
            SELECT ref_id FROM chain ORDER BY depth
            """,
        (ref_id, max_hops),
    ).fetchall()


def served_quests_with_priority(
    conn: Connection[Any] | Cursor[Any], *, link_visibility_sql: str, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read served quest ids, titles and priorities for the supplied sources."""
    return conn.execute(
        f"""
            SELECT l.src_ref_id, q.ref_id, q.title, q.prio
              FROM links l JOIN refs q ON q.ref_id = l.dst_ref_id
             WHERE l.src_ref_id = ANY(%s) AND l.relation = 'serves'
               AND q.kind = 'quest' AND q.retired_at IS NULL
               AND {link_visibility_sql}
            """,
        (ref_ids,),
    ).fetchall()


def open_dependents_counts(
    conn: Connection[Any] | Cursor[Any],
    *,
    link_visibility_sql: str,
    blocker_terminal_sql: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Count live, unresolved, nonterminal dependents per blocked-by target."""
    return conn.execute(
        f"""
            SELECT l.dst_ref_id, COUNT(DISTINCT l.src_ref_id)
              FROM links l JOIN refs s ON s.ref_id = l.src_ref_id
             WHERE l.dst_ref_id = ANY(%s) AND l.relation = 'blocked-by'
               AND s.retired_at IS NULL
               AND {link_visibility_sql}
               AND s.resolved_at IS NULL
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = s.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open'
                   ) NOT IN {blocker_terminal_sql}
             GROUP BY l.dst_ref_id
            """,
        (ref_ids,),
    ).fetchall()


def live_siblings(
    conn: Connection[Any] | Cursor[Any],
    *,
    refs_visibility_sql: str,
    parent_id: int | None,
    ref_id: int,
) -> list[tuple[Any, ...]]:
    """Read visible live todo siblings other than the supplied record."""
    return conn.execute(
        "SELECT ref_id, title FROM refs WHERE parent_id = %s AND ref_id <> %s"
        " AND kind = 'todo' AND retired_at IS NULL AND "
        + refs_visibility_sql
        + " ORDER BY COALESCE(prio, 5), ref_id",
        (parent_id, ref_id),
    ).fetchall()


def open_blocker_targets(
    conn: Connection[Any] | Cursor[Any],
    *,
    open_blocker_sql: str,
    link_visibility_sql: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read visible open blocked-by targets in source and target order."""
    return conn.execute(
        f"""SELECT l.src_ref_id, b.kind, b.ref_id FROM links l
            JOIN refs b ON b.ref_id = l.dst_ref_id
            WHERE {open_blocker_sql}
              AND {link_visibility_sql}
            ORDER BY l.src_ref_id, b.ref_id""",
        (ref_ids,),
    ).fetchall()


def sources_with_open_blockers(
    conn: Connection[Any] | Cursor[Any], *, open_blocker_sql: str, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read sources held by an open blocker, including private targets."""
    return conn.execute(
        f"""SELECT DISTINCT l.src_ref_id FROM links l
            JOIN refs b ON b.ref_id = l.dst_ref_id
            WHERE {open_blocker_sql}""",
        (ref_ids,),
    ).fetchall()


def sources_with_undone_blockers(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read sources whose predecessor is missing, retired or lacks done status."""
    return conn.execute(
        """SELECT DISTINCT l.src_ref_id FROM links l
            LEFT JOIN refs b ON b.ref_id = l.dst_ref_id
            WHERE l.src_ref_id = ANY(%s) AND l.relation = 'blocked-by'
              AND (b.ref_id IS NULL OR b.retired_at IS NOT NULL
                   OR NOT EXISTS (
                       SELECT 1 FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                          AND t.value = 'done'))""",
        (ref_ids,),
    ).fetchall()


def served_quest_ids(
    conn: Connection[Any] | Cursor[Any],
    *,
    link_visibility_sql: str,
    ancestor_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read visible live serves links from the supplied ancestor ids to quests."""
    return conn.execute(
        "SELECT l.src_ref_id, l.dst_ref_id FROM links l "
        "JOIN refs q ON q.ref_id = l.dst_ref_id "
        "WHERE l.src_ref_id = ANY(%s) AND l.relation = 'serves' "
        "AND q.kind = 'quest' AND q.retired_at IS NULL AND " + link_visibility_sql,
        (ancestor_ids,),
    ).fetchall()


def first_live_gripe_target(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, relation: str
) -> tuple[Any, ...] | None:
    """Read the first live gripe target of an outgoing relation."""
    return conn.execute(
        "SELECT l.dst_ref_id FROM links l JOIN refs r "
        "ON r.ref_id = l.dst_ref_id "
        "WHERE l.src_ref_id = %s AND l.relation = %s "
        "AND r.kind = 'gripe' AND r.retired_at IS NULL "
        "ORDER BY l.dst_ref_id LIMIT 1",
        (ref_id, relation),
    ).fetchone()


def first_live_gripe_source(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, relation: str
) -> tuple[Any, ...] | None:
    """Read the first live gripe source of an incoming relation."""
    return conn.execute(
        "SELECT l.src_ref_id FROM links l JOIN refs r "
        "ON r.ref_id = l.src_ref_id "
        "WHERE l.dst_ref_id = %s AND l.relation = %s "
        "AND r.kind = 'gripe' AND r.retired_at IS NULL "
        "ORDER BY l.src_ref_id LIMIT 1",
        (ref_id, relation),
    ).fetchone()
