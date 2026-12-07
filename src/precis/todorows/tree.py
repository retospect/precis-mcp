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


def live_incoming_relations(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, relations: list[str]
) -> list[tuple[Any, ...]]:
    """Read live incoming sources, relation names and source kinds."""
    return conn.execute(
        "SELECT l.src_ref_id, l.relation, r.kind FROM links l "
        "JOIN refs r ON r.ref_id = l.src_ref_id "
        "WHERE l.dst_ref_id = %s AND l.relation = ANY(%s) "
        "AND r.retired_at IS NULL",
        (ref_id, relations),
    ).fetchall()


def live_waiting_records(
    conn: Connection[Any] | Cursor[Any], *, waiting_tag: str
) -> list[tuple[Any, ...]]:
    """Read live records carrying the supplied waiting tag."""
    return conn.execute(
        "SELECT rt.ref_id, 'waiting-for', r.kind FROM ref_tags rt "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "JOIN refs r ON r.ref_id = rt.ref_id "
        "WHERE t.namespace = 'OPEN' AND t.value = %s "
        "AND r.retired_at IS NULL",
        (waiting_tag,),
    ).fetchall()


def live_blocker_count(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, terminal_sql: str
) -> tuple[Any, ...] | None:
    """Count live blockers without a terminal status."""
    return conn.execute(
        "SELECT count(*) FROM links l JOIN refs b "
        " ON b.ref_id = l.dst_ref_id "
        "WHERE l.src_ref_id = %s AND l.relation = 'blocked-by' "
        " AND b.retired_at IS NULL "
        " AND COALESCE((SELECT t.value FROM ref_tags rt "
        "   JOIN tags t ON t.tag_id = rt.tag_id "
        "   WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS' "
        "   LIMIT 1), 'open') NOT IN " + terminal_sql,
        (ref_id,),
    ).fetchone()


def live_fixed_gripes(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read live gripe targets of outgoing fixes links."""
    return conn.execute(
        "SELECT l.dst_ref_id FROM links l "
        "JOIN refs r ON r.ref_id = l.dst_ref_id "
        "WHERE l.src_ref_id = %s AND l.relation = 'fixes' "
        "AND r.kind = 'gripe' AND r.retired_at IS NULL",
        (ref_id,),
    ).fetchall()


def live_plan_nodes(
    conn: Connection[Any] | Cursor[Any], *, root_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read live todo nodes tagged with the supplied plan roots."""
    return conn.execute(
        """
        SELECT r.ref_id, n.ref_id
          FROM refs r
          JOIN tags p ON p.namespace = 'OPEN' AND p.value = 'plan:' || r.ref_id
          JOIN ref_tags pt ON pt.tag_id = p.tag_id
          JOIN refs n ON n.ref_id = pt.ref_id
         WHERE r.ref_id = ANY(%s)
           AND n.kind = 'todo' AND n.retired_at IS NULL
         ORDER BY r.ref_id, n.ref_id
        """,
        (root_ids,),
    ).fetchall()


def live_plan_targets_and_builds(
    conn: Connection[Any] | Cursor[Any],
    *,
    build_ops: list[str],
    build_task_class: str,
    terminal_todo_statuses: list[str],
    source_todo_key: str,
    terminal_statuses: list[str],
) -> list[tuple[Any, ...]]:
    """Read live plan roots, related targets and nonterminal build nodes."""
    return conn.execute(
        """
        SELECT r.ref_id,
               COALESCE(array_agg(DISTINCT g.ref_id)
                        FILTER (WHERE g.kind = 'gripe'), '{}'),
               COALESCE(array_agg(DISTINCT g.ref_id)
                        FILTER (WHERE g.kind = 'todo'), '{}'),
               (SELECT array_agg(bn.ref_id ORDER BY bn.ref_id)
                  FROM refs bn
                  JOIN ref_tags bpt ON bpt.ref_id = bn.ref_id
                  JOIN tags bp ON bp.tag_id = bpt.tag_id
                             AND bp.namespace = 'OPEN'
                             AND bp.value = 'plan:' || r.ref_id
                 WHERE bn.kind = 'todo' AND bn.retired_at IS NULL
                   AND COALESCE(bn.meta->'op'->>'type', bn.meta->>'op')
                       = ANY(%s)
                   AND COALESCE(bn.meta->>'task_class', %s) = %s
                   AND NOT EXISTS (SELECT 1 FROM ref_tags bst
                                     JOIN tags bs ON bs.tag_id = bst.tag_id
                                    WHERE bst.ref_id = bn.ref_id
                                      AND bs.namespace = 'STATUS'
                                      AND bs.value = ANY(%s)))
          FROM refs r
          JOIN links l ON l.src_ref_id = r.ref_id AND l.relation = 'related-to'
          JOIN refs g ON g.ref_id = l.dst_ref_id
                     AND (g.kind = 'gripe'
                          OR (g.kind = 'todo'
                              AND r.meta->>%s = g.ref_id::text))
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND EXISTS (SELECT 1 FROM ref_tags pt JOIN tags p ON p.tag_id = pt.tag_id
                        WHERE pt.ref_id = r.ref_id AND p.namespace = 'OPEN'
                          AND p.value = 'plan:' || r.ref_id)
           AND NOT EXISTS (SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id
                            WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'
                              AND s.value = ANY(%s))
         GROUP BY r.ref_id
         ORDER BY r.ref_id
        """,
        (
            build_ops,
            build_task_class,
            build_task_class,
            terminal_todo_statuses,
            source_todo_key,
            terminal_statuses,
        ),
    ).fetchall()


def live_plan_ask(
    conn: Connection[Any] | Cursor[Any], *, plan_tag: str, terminal_statuses: list[str]
) -> tuple[Any, ...] | None:
    """Read a marker for a nonterminal ask under the supplied plan tag."""
    return conn.execute(
        """
        SELECT 1 FROM refs a
          JOIN ref_tags pt ON pt.ref_id = a.ref_id
          JOIN tags p ON p.tag_id = pt.tag_id
                     AND p.namespace = 'OPEN' AND p.value = %s
         WHERE a.kind = 'todo' AND a.retired_at IS NULL
           AND (jsonb_typeof(a.meta->'ask') = 'object'
                OR EXISTS (SELECT 1 FROM ref_tags xt
                             JOIN tags x ON x.tag_id = xt.tag_id
                            WHERE xt.ref_id = a.ref_id
                              AND x.namespace = 'OPEN'
                              AND x.value LIKE 'ask-user%%'))
           AND NOT EXISTS (SELECT 1 FROM ref_tags st
                             JOIN tags s ON s.tag_id = st.tag_id
                            WHERE st.ref_id = a.ref_id
                              AND s.namespace = 'STATUS'
                              AND s.value = ANY(%s))
         LIMIT 1
        """,
        (plan_tag, terminal_statuses),
    ).fetchone()


def related_work_in_flight_sql(*, factory_build_tag: str) -> str:
    """Build the related todo predicate for work in flight."""
    return f"""(COALESCE(jsonb_typeof(t.meta->'ask') = 'object', FALSE)
    OR EXISTS (SELECT 1 FROM ref_tags pt JOIN tags p ON p.tag_id = pt.tag_id
                WHERE pt.ref_id = t.ref_id AND p.namespace = 'OPEN'
                  AND p.value = 'plan:' || t.ref_id)
    OR EXISTS (SELECT 1 FROM ref_tags ct JOIN tags c ON c.tag_id = ct.tag_id
                WHERE ct.ref_id = t.ref_id AND c.namespace = 'OPEN'
                  AND c.value LIKE 'claimed-by:%%'
                  AND (ct.expires_at IS NULL OR ct.expires_at > now()))
    OR EXISTS (SELECT 1 FROM ref_tags dt JOIN tags d ON d.tag_id = dt.tag_id
                WHERE dt.ref_id = t.ref_id AND d.namespace = 'STATUS'
                  AND d.value = 'doing')
    OR EXISTS (SELECT 1 FROM ref_tags ft JOIN tags f ON f.tag_id = ft.tag_id
                WHERE ft.ref_id = t.ref_id AND f.namespace = 'OPEN'
                  AND f.value = '{factory_build_tag}'))"""


def exclude_todo_chain_ancestors_sql() -> str:
    """Build the exclusion for active todo-chain ancestors."""
    return (
        " AND NOT EXISTS (WITH RECURSIVE up(ref_id, parent_id) AS ("
        "SELECT ref_id, parent_id FROM refs WHERE ref_id = r.parent_id "
        "UNION SELECT x.ref_id, x.parent_id FROM refs x "
        "JOIN up ON x.ref_id = up.parent_id) "
        "SELECT 1 FROM up JOIN refs a ON a.ref_id = up.ref_id "
        "AND a.kind = 'todo' AND a.retired_at IS NULL "
        "AND EXISTS (SELECT 1 FROM ref_tags pt JOIN tags p "
        "ON p.tag_id = pt.tag_id WHERE pt.ref_id = a.ref_id "
        "AND p.namespace = 'OPEN' AND p.value = 'plan:' || a.ref_id) "
        "AND NOT EXISTS (SELECT 1 FROM ref_tags st JOIN tags s "
        "ON s.tag_id = st.tag_id WHERE st.ref_id = a.ref_id "
        "AND s.namespace = 'STATUS' AND s.value = ANY(%s)) "
        "AND EXISTS (SELECT 1 FROM links l JOIN refs g "
        "ON g.ref_id = l.dst_ref_id "
        "WHERE l.src_ref_id = a.ref_id AND l.relation = 'related-to' "
        "AND g.kind = 'todo' AND a.meta->>%s = g.ref_id::text))"
    )


def live_gripe_blockers(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], fence_sql: str
) -> Cursor[Any]:
    """Iterate live nonterminal gripe blockers for the supplied sources."""
    return conn.execute(
        f"""
        SELECT l.src_ref_id, l.dst_ref_id FROM links l
          JOIN refs g ON g.ref_id = l.dst_ref_id
         WHERE l.src_ref_id = ANY(%s) AND l.relation = 'blocked-by'
           AND g.kind = 'gripe' AND g.retired_at IS NULL
           AND {fence_sql}
           AND NOT EXISTS (
               SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                WHERE rt.ref_id = g.ref_id AND t.namespace = 'STATUS'
                  AND t.value IN ('done', 'wontfix')
           )
        """,
        (ref_ids,),
    )


def live_nonterminal_child(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int, terminal_statuses: list[str]
) -> tuple[Any, ...] | None:
    """Read a marker for a live nonterminal todo child."""
    return conn.execute(
        """
        SELECT 1 FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL AND r.parent_id = %s
           AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                              AND t.value = ANY(%s))
         LIMIT 1
        """,
        (parent_id, terminal_statuses),
    ).fetchone()


def live_todo_children_with_ask_and_status(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int
) -> Cursor[Any]:
    """Iterate live todo children with their ask flags and status values."""
    return conn.execute(
        """
    SELECT c.ref_id, jsonb_typeof(c.meta->'ask') = 'object',
           (SELECT t.value FROM ref_tags ct JOIN tags t USING (tag_id)
             WHERE ct.ref_id = c.ref_id AND t.namespace = 'STATUS' LIMIT 1)
      FROM refs c
     WHERE c.kind = 'todo' AND c.retired_at IS NULL AND c.parent_id = %s
     ORDER BY c.ref_id
""",
        (parent_id,),
    )


def live_ancestor_ids(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read live ancestors nearest first, bounded at twenty-five hops."""
    return conn.execute(
        """
        WITH RECURSIVE up(ref_id, parent_id, lvl) AS (
            SELECT ref_id, parent_id, 0 FROM refs WHERE ref_id = %s
            UNION ALL
            SELECT r.ref_id, r.parent_id, up.lvl + 1
              FROM refs r JOIN up ON r.ref_id = up.parent_id
             WHERE r.retired_at IS NULL AND up.lvl < 25
        )
        SELECT ref_id FROM up WHERE lvl > 0 ORDER BY lvl
        """,
        (ref_id,),
    ).fetchall()


def blockers_with_status_and_pending_land(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read live blockers, their status and pending-land flags."""
    return conn.execute(
        """
            SELECT l.dst_ref_id,
                   (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                     LIMIT 1),
                   (
                     jsonb_typeof(b.meta->'pending_land') = 'object'
                     OR (b.meta->>'preland_defer_failed' IS NOT NULL
                         AND EXISTS (
                           SELECT 1 FROM ref_tags rt2 JOIN tags t2 USING (tag_id)
                            WHERE rt2.ref_id = b.ref_id
                              AND t2.namespace = 'STATUS' AND t2.value = 'done'))
                     OR (
                       b.meta->'generate'->>'role' = 'reviewer'
                       AND EXISTS (
                         SELECT 1
                           FROM refs t
                          WHERE t.retired_at IS NULL
                            AND t.kind = 'todo'
                            AND jsonb_typeof(t.meta->'pending_land') = 'object'
                            AND (
                              (
                                t.ref_id::text = substring(
                                  b.meta->'generate'->>'from'
                                  from '^[[:space:]]*td([0-9]+)[[:space:]]*$')
                                AND NOT EXISTS (
                                  SELECT 1 FROM refs c
                                   WHERE c.parent_id = t.ref_id
                                     AND c.retired_at IS NULL
                                     AND c.kind = 'todo'
                                     AND NOT COALESCE(c.meta ? 'ask', FALSE)
                                )
                              )
                              OR (
                                t.parent_id::text = substring(
                                  b.meta->'generate'->>'from'
                                  from '^[[:space:]]*td([0-9]+)[[:space:]]*$')
                                AND NOT COALESCE(t.meta ? 'ask', FALSE)
                              )
                            )
                       )
                     )
                   ) AS land_held
              FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE l.src_ref_id = %s AND l.relation = 'blocked-by'
               AND b.retired_at IS NULL
             ORDER BY l.dst_ref_id
            """,
        (ref_id,),
    ).fetchall()


def remaining_todo_children_count(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int, leaving_ids: list[int]
) -> tuple[Any, ...] | None:
    """Count live todo children outside the supplied leaving ids."""
    return conn.execute(
        "SELECT count(*) FROM refs WHERE parent_id = %s AND kind = 'todo' "
        "AND retired_at IS NULL AND NOT (ref_id = ANY(%s))",
        (parent_id, leaving_ids),
    ).fetchone()


def blocked_by_targets(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read blocked-by targets of the supplied sources."""
    return conn.execute(
        "SELECT dst_ref_id FROM links WHERE relation = 'blocked-by' "
        "AND src_ref_id = ANY(%s)",
        (ref_ids,),
    ).fetchall()


def blocked_by_sources(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read blocked-by sources of the supplied target in id order."""
    return conn.execute(
        "SELECT src_ref_id FROM links WHERE relation = 'blocked-by' "
        "AND dst_ref_id = %s ORDER BY src_ref_id",
        (ref_id,),
    ).fetchall()


def nonterminal_sibling_dependents(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, terminal_statuses: list[str]
) -> list[tuple[Any, ...]]:
    """Read live nonterminal dependents sharing the supplied record's parent."""
    return conn.execute(
        """
            WITH RECURSIVE dep(id) AS (
                SELECT l.src_ref_id FROM links l
                 WHERE l.relation = 'blocked-by' AND l.dst_ref_id = %s
                UNION
                SELECT l.src_ref_id FROM links l JOIN dep ON l.dst_ref_id = dep.id
                 WHERE l.relation = 'blocked-by'
            )
            SELECT r.ref_id FROM refs r JOIN dep ON dep.id = r.ref_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.parent_id IS NOT DISTINCT FROM
                   (SELECT parent_id FROM refs WHERE ref_id = %s)
               AND NOT EXISTS (SELECT 1 FROM ref_tags st JOIN tags s USING (tag_id)
                                WHERE st.ref_id = r.ref_id
                                  AND s.namespace = 'STATUS' AND s.value = ANY(%s))
             ORDER BY r.ref_id
            """,
        (ref_id, ref_id, terminal_statuses),
    ).fetchall()


def related_todo_sources_without_meta_key(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, meta_key: str
) -> list[tuple[Any, ...]]:
    """Read related live todo sources without the supplied metadata value."""
    return conn.execute(
        """
                SELECT root.ref_id FROM links l
                  JOIN refs root ON root.ref_id = l.src_ref_id
                 WHERE l.dst_ref_id = %s AND l.relation = 'related-to'
                   AND root.kind = 'todo' AND root.retired_at IS NULL
                   AND root.meta ->> %s::text IS NULL
                """,
        (ref_id, meta_key),
    ).fetchall()


def live_todos_with_plan_tag(
    conn: Connection[Any] | Cursor[Any], *, plan_tag: str
) -> list[tuple[Any, ...]]:
    """Read live todos carrying a plan tag, with metadata and status."""
    return conn.execute(
        """
            SELECT r.ref_id, r.meta,
                   (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1)
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                              AND t.value = %s)
             ORDER BY r.ref_id
            """,
        (plan_tag,),
    ).fetchall()


def approval_blocker_ids(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read live approval-ask blockers in id order."""
    return conn.execute(
        """
            SELECT b.ref_id FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
             WHERE l.relation = 'blocked-by' AND l.src_ref_id = %s
               AND b.retired_at IS NULL AND b.meta -> 'ask' ->> 'kind' = 'approval'
             ORDER BY b.ref_id
            """,
        (ref_id,),
    ).fetchall()


def related_live_gripe_targets(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read related live gripe targets of the supplied sources."""
    return conn.execute(
        """
            SELECT l.src_ref_id, l.dst_ref_id
              FROM links l JOIN refs g ON g.ref_id = l.dst_ref_id
             WHERE l.src_ref_id = ANY(%s) AND l.relation = 'related-to'
               AND g.kind = 'gripe' AND g.retired_at IS NULL
             ORDER BY l.dst_ref_id
            """,
        (ref_ids,),
    ).fetchall()


def nearest_plan_tag(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, max_depth: int
) -> tuple[Any, ...] | None:
    """Read the nearest ancestor plan tag within the supplied depth."""
    return conn.execute(
        """
            WITH RECURSIVE chain AS (
                SELECT ref_id, parent_id, 0 AS depth FROM refs
                 WHERE ref_id = %s AND retired_at IS NULL
                UNION ALL
                SELECT r.ref_id, r.parent_id, c.depth + 1 FROM refs r
                  JOIN chain c ON r.ref_id = c.parent_id
                 WHERE r.retired_at IS NULL AND c.depth < %s
            )
            SELECT t.value FROM chain c
              JOIN ref_tags rt ON rt.ref_id = c.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE t.namespace = 'OPEN' AND t.value LIKE 'plan:%%'
             ORDER BY c.depth
             LIMIT 1
            """,
        (ref_id, max_depth),
    ).fetchone()


def ancestor_bound_draft(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a live draft bound to the record or an ancestor."""
    return conn.execute(
        """
            WITH RECURSIVE anc AS (
                SELECT ref_id, parent_id FROM refs WHERE ref_id = %s
                UNION ALL
                SELECT r.ref_id, r.parent_id
                  FROM refs r JOIN anc a ON r.ref_id = a.parent_id
            )
            SELECT l.src_ref_id, dr.title,
                   (SELECT id_value FROM ref_identifiers ri
                     WHERE ri.ref_id = l.src_ref_id AND ri.id_kind = 'cite_key'
                     ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug,
                   dr.meta->'workspace'->>'format' AS fmt
              FROM links l JOIN refs dr ON dr.ref_id = l.src_ref_id
             WHERE l.relation = 'draft-of'
               AND l.dst_ref_id IN (SELECT ref_id FROM anc)
               AND dr.retired_at IS NULL
             LIMIT 1
            """,
        (ref_id,),
    ).fetchone()


def ancestor_cfp_requirement(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a live call for proposals required by the record or an ancestor."""
    return conn.execute(
        """
            WITH RECURSIVE anc AS (
                SELECT ref_id, parent_id FROM refs WHERE ref_id = %s
                UNION ALL
                SELECT r.ref_id, r.parent_id
                  FROM refs r JOIN anc a ON r.ref_id = a.parent_id
            )
            SELECT cf.ref_id, cf.title,
                   (SELECT id_value FROM ref_identifiers ri
                     WHERE ri.ref_id = cf.ref_id AND ri.id_kind = 'cite_key'
                     ORDER BY ri.created_at, ri.id_value LIMIT 1) AS slug
              FROM links l JOIN refs cf ON cf.ref_id = l.dst_ref_id
             WHERE l.relation = 'has-requirement'
               AND l.src_ref_id IN (SELECT ref_id FROM anc)
               AND cf.kind = 'cfp'
               AND cf.retired_at IS NULL
             LIMIT 1
            """,
        (ref_id,),
    ).fetchone()


def ancestor_draft_source(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a draft-of source linked to the record or an ancestor."""
    return conn.execute(
        """
            WITH RECURSIVE anc AS (
                SELECT ref_id, parent_id FROM refs WHERE ref_id = %s
                UNION ALL
                SELECT r.ref_id, r.parent_id
                  FROM refs r JOIN anc a ON r.ref_id = a.parent_id
            )
            SELECT l.src_ref_id FROM links l
             WHERE l.relation = 'draft-of'
               AND l.dst_ref_id IN (SELECT ref_id FROM anc)
             LIMIT 1
            """,
        (ref_id,),
    ).fetchone()


def topmost_ancestor(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, max_depth: int
) -> tuple[Any, ...] | None:
    """Read the topmost ancestor within the supplied depth."""
    return conn.execute(
        """
            WITH RECURSIVE up (ref_id, parent_id, depth) AS (
                SELECT r.ref_id, r.parent_id, 0
                  FROM refs r WHERE r.ref_id = %(id)s
                UNION ALL
                SELECT p.ref_id, p.parent_id, u.depth + 1
                  FROM up u JOIN refs p ON p.ref_id = u.parent_id
                 WHERE u.depth < %(max_depth)s
            )
            SELECT ref_id FROM up ORDER BY depth DESC LIMIT 1
            """,
        {"id": ref_id, "max_depth": max_depth},
    ).fetchone()


def live_parent_identity(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a live parent's id and title."""
    return conn.execute(
        "SELECT p.ref_id, p.title FROM refs p "
        "JOIN refs c ON c.parent_id = p.ref_id "
        "WHERE c.ref_id = %s AND p.retired_at IS NULL",
        (ref_id,),
    ).fetchone()


def linked_gripe_paper_memory_context(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, limit: int
) -> list[tuple[Any, ...]]:
    """Read linked live gripes, papers and memories with titles and status."""
    return conn.execute(
        """
            SELECT o.ref_id, o.kind, o.title, l.relation,
                   COALESCE((SELECT t.value FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = o.ref_id AND t.namespace = 'STATUS'
                     LIMIT 1), 'open')
              FROM links l JOIN refs o
                ON o.ref_id = CASE WHEN l.src_ref_id = %s
                                   THEN l.dst_ref_id ELSE l.src_ref_id END
             WHERE (l.src_ref_id = %s OR l.dst_ref_id = %s)
               AND o.kind IN ('gripe', 'paper', 'memory')
               AND o.retired_at IS NULL
             ORDER BY o.ref_id LIMIT %s
            """,
        (ref_id, ref_id, ref_id, limit),
    ).fetchall()
