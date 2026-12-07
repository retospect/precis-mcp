"""Reads of the old tables used only by the todorows comparison commands.

They explain a difference between an old reader and its core form; they
answer nothing for the factory and go when the old tables go.
"""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


def plan_taggings(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int] | None = None
) -> list[tuple[Any, ...]]:
    """Live todo id and each old OPEN plan value; None for an untagged todo.

    Include untagged records to explain membership acquired by tree position.
    Expired tags are included, as in the old plan readers.
    """
    return conn.execute(
        "SELECT r.ref_id, p.value FROM refs r LEFT JOIN ("
        " SELECT rt.ref_id, t.value FROM ref_tags rt JOIN tags t USING (tag_id)"
        " WHERE t.namespace = 'OPEN' AND starts_with(t.value, 'plan:')"
        ") p ON p.ref_id = r.ref_id"
        " WHERE r.kind = 'todo' AND r.retired_at IS NULL"
        " AND (%s::bigint[] IS NULL OR r.ref_id = ANY(%s))",
        (ref_ids, ref_ids),
    ).fetchall()


def open_and_flag_taggings(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """``(ref_id, namespace, value, expired)`` of the records' OPEN and FLAG tags."""
    return conn.execute(
        "SELECT rt.ref_id, t.namespace, t.value,"
        " COALESCE(rt.expires_at <= now(), false)"
        " FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " WHERE rt.ref_id = ANY(%s) AND t.namespace IN ('OPEN', 'FLAG')",
        (ref_ids,),
    ).fetchall()


def closed_gripes(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """The gripes among ref_ids with a done or wontfix STATUS."""
    return conn.execute(
        "SELECT r.ref_id FROM refs r WHERE r.ref_id = ANY(%s) AND r.kind = 'gripe'"
        " AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'"
        " AND t.value IN ('done', 'wontfix'))",
        (ref_ids,),
    ).fetchall()


def open_values_only_closed_or_expired(
    conn: Connection[Any] | Cursor[Any], *, values: list[str]
) -> list[tuple[Any, ...]]:
    """Per OPEN value on live gripes: whether every carrier is done, wontfix or expired."""
    return conn.execute(
        "SELECT t.value, bool_and(COALESCE(rt.expires_at <= now(), false) OR EXISTS ("
        "   SELECT 1 FROM ref_tags st JOIN tags s ON s.tag_id = st.tag_id"
        "    WHERE st.ref_id = r.ref_id AND s.namespace = 'STATUS'"
        "      AND s.value IN ('done', 'wontfix')))"
        " FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " JOIN refs r ON r.ref_id = rt.ref_id"
        " WHERE t.namespace = 'OPEN' AND t.value = ANY(%s)"
        "   AND r.kind = 'gripe' AND r.retired_at IS NULL"
        " GROUP BY t.value",
        (values,),
    ).fetchall()


def resolved_records(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """The records among ref_ids with resolved_at set."""
    return conn.execute(
        "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) AND resolved_at IS NOT NULL",
        (ref_ids,),
    ).fetchall()


def supersedes_edges(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Old supersedes edges of a record in either spelling.

    Relation, source, destination, and whether the edge is the inverse
    spelling (stored from the superseded record to ref_id).
    """
    return conn.execute(
        """
        SELECT l.relation, l.src_ref_id, l.dst_ref_id, l.relation <> 'supersedes'
          FROM links l
         WHERE (l.relation = 'supersedes' AND l.src_ref_id = %s)
            OR (l.relation = (SELECT inverse_slug FROM relations
                               WHERE slug = 'supersedes')
                AND l.relation <> 'supersedes' AND l.dst_ref_id = %s)
        """,
        (ref_id, ref_id),
    ).fetchall()


def related_edges(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Old related-to edges touching ref_ids, as stored: source, destination."""
    return conn.execute(
        """
        SELECT src_ref_id, dst_ref_id FROM links
         WHERE relation = 'related-to'
           AND (src_ref_id = ANY(%s) OR dst_ref_id = ANY(%s))
        """,
        (ref_ids, ref_ids),
    ).fetchall()


def blocker_edges(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_ids: list[int],
    incoming: bool = False,
    recursive: bool = False,
) -> list[tuple[Any, ...]]:
    """Old edge id, blocked source, blocker, and whether spelled blocked-by.

    Include inverse-spelled edges to explain the copy's canonicalization.
    Recursive scope follows only old blocked-by edges, as the sibling reader
    did; intermediate kinds, liveness and statuses do not limit that walk.
    """
    return conn.execute(
        """
        WITH RECURSIVE edges AS MATERIALIZED (
            SELECT l.link_id,
                   CASE WHEN l.relation = 'blocked-by' THEN l.src_ref_id
                        ELSE l.dst_ref_id END AS src,
                   CASE WHEN l.relation = 'blocked-by' THEN l.dst_ref_id
                        ELSE l.src_ref_id END AS dst,
                   l.relation = 'blocked-by' AS direct
              FROM links l
             WHERE l.relation = 'blocked-by' OR l.relation = (
                 SELECT inverse_slug FROM relations WHERE slug = 'blocked-by')
        ), reach(id) AS (
            SELECT unnest(%s::bigint[])
            UNION
            SELECT e.src FROM edges e JOIN reach r ON e.dst = r.id
             WHERE %s AND e.direct
        )
        SELECT e.link_id, e.src, e.dst, e.direct FROM edges e
         WHERE (%s AND e.dst IN (SELECT id FROM reach))
            OR (NOT %s AND e.src = ANY(%s))
        """,
        (ref_ids, recursive, incoming, incoming, ref_ids),
    ).fetchall()


def write_sample_gripes(
    conn: Connection[Any] | Cursor[Any], *, limit: int, seed: int, fixes: bool
) -> list[tuple[Any, ...]]:
    """A deterministic sample of live, nonterminal gripes, optionally with a fix tag.

    Nonterminal is any STATUS but done and wontfix (triaged, needs_spec,
    parked, fixing and so on), as the gripe repair pass reads it.
    """
    return conn.execute(
        """
        SELECT r.ref_id FROM refs r
         WHERE r.kind = 'gripe' AND r.retired_at IS NULL
           AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                              AND t.value IN ('done', 'wontfix'))
           AND (NOT %s OR EXISTS (
               SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                WHERE rt.ref_id = r.ref_id AND t.namespace IN ('OPEN', 'FLAG')
                  AND starts_with(t.value, 'fix:')
                  AND (rt.expires_at IS NULL OR rt.expires_at > now())))
         ORDER BY md5(r.ref_id::text || ':' || %s::text), r.ref_id LIMIT %s
        """,
        (fixes, seed, limit),
    ).fetchall()


def written_refs(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Id, kind, title, parent and metadata of a writer's records."""
    return conn.execute(
        "SELECT ref_id, kind, title, parent_id, meta FROM refs "
        "WHERE ref_id = ANY(%s) ORDER BY ref_id",
        (ref_ids,),
    ).fetchall()


def write_sample_slice_todos(
    conn: Connection[Any] | Cursor[Any], *, limit: int, seed: int
) -> list[tuple[Any, ...]]:
    """Live open todos for outcome recording, without requiring plan membership."""
    return conn.execute(
        "SELECT r.ref_id FROM refs r WHERE r.kind = 'todo' "
        "AND r.retired_at IS NULL AND EXISTS ("
        " SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)"
        " WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' AND t.value = 'open')"
        " ORDER BY md5(r.ref_id::text || ':' || %s::text), r.ref_id LIMIT %s",
        (seed, limit),
    ).fetchall()


def old_table_counts(conn: Connection[Any] | Cursor[Any]) -> tuple[Any, ...] | None:
    """Row counts of the frozen old content tables: refs, chunks, ref_tags, links."""
    return conn.execute(
        "SELECT (SELECT count(*) FROM refs), (SELECT count(*) FROM chunks), "
        "(SELECT count(*) FROM ref_tags), (SELECT count(*) FROM links)"
    ).fetchone()


def write_sample_gripe_fixes(
    conn: Connection[Any] | Cursor[Any],
    *,
    limit: int,
    seed: int,
    gripe_settled: list[str],
    todo_terminal: list[str],
) -> list[tuple[Any, ...]]:
    """Live unsettled gripe, live nonterminal fix todo and the gripe's old status.

    The land resolution writer acts on any gripe that is not settled, so any
    such pair exercises it; the caller keeps pairs whose gripe status core
    still shares, so both sides start alike.
    """
    return conn.execute(
        "SELECT gripe, todo, gripe_status FROM (SELECT DISTINCT g.ref_id AS gripe, "
        "t.ref_id AS todo, gs.value AS gripe_status FROM refs g "
        "JOIN links l ON l.dst_ref_id = g.ref_id AND l.relation = 'fixes' "
        "JOIN refs t ON t.ref_id = l.src_ref_id AND t.kind = 'todo' "
        "JOIN ref_tags grt ON grt.ref_id = g.ref_id "
        "JOIN tags gs ON gs.tag_id = grt.tag_id AND gs.namespace = 'STATUS' "
        "JOIN ref_tags trt ON trt.ref_id = t.ref_id "
        "JOIN tags ts ON ts.tag_id = trt.tag_id AND ts.namespace = 'STATUS' "
        "WHERE g.kind = 'gripe' AND g.retired_at IS NULL AND t.retired_at IS NULL "
        "AND gs.value <> ALL(%s) AND ts.value <> ALL(%s)) pairs "
        "ORDER BY md5(gripe::text || ':' || todo::text || ':' || %s::text), gripe, todo LIMIT %s",
        (gripe_settled, todo_terminal, seed, limit),
    ).fetchall()


def write_sample_todos(
    conn: Connection[Any] | Cursor[Any],
    *,
    limit: int,
    seed: int,
    roots_only: bool = False,
) -> list[tuple[Any, ...]]:
    """Open todo and its outer live plan root, within the tick's depth limit.

    Resolve the same self plan tag and metadata root shapes as the old
    ``_plan_root_of``. A sampled todo must be reachable by ``_load`` from
    that root on both sides; old job parents cannot provide core membership.
    """
    return conn.execute(
        """
        WITH RECURSIVE walk(origin, id, parent_id, meta, depth) AS (
            SELECT ref_id, ref_id, parent_id, meta, 0 FROM refs r
             WHERE kind = 'todo' AND retired_at IS NULL
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                      AND t.value IN ('done', 'won''t-do', 'auto-timeout'))
            UNION ALL
            SELECT w.origin, r.ref_id, r.parent_id, r.meta, w.depth + 1
              FROM walk w JOIN refs r ON r.ref_id = w.parent_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL AND w.depth < 25
        ), roots AS (
            SELECT DISTINCT ON (w.origin) w.origin, w.id, w.depth
              FROM walk w
             WHERE NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                    WHERE rt.ref_id = w.id AND t.namespace = 'STATUS'
                      AND t.value IN ('done', 'won''t-do', 'auto-timeout'))
               AND (w.meta->'gate' IS NOT NULL AND w.meta->'gate' <> 'null'::jsonb
                 OR w.meta->'loop' IS NOT NULL AND w.meta->'loop' <> 'null'::jsonb
                 OR w.meta->'generate' IS NOT NULL AND w.meta->'generate' <> 'null'::jsonb
                 OR w.meta->'auto_close' = 'true'::jsonb
                 OR EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                      WHERE rt.ref_id = w.id AND t.namespace = 'OPEN'
                        AND t.value = 'plan:' || w.id))
             ORDER BY w.origin, w.depth DESC
        )
        SELECT origin, id FROM roots WHERE depth <= 10 AND (NOT %s OR depth = 0)
         ORDER BY md5(origin::text || ':' || %s::text), origin LIMIT %s
        """,
        (roots_only, seed, limit),
    ).fetchall()


def written_events(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], core: bool
) -> list[tuple[Any, ...]]:
    """Event id, owner, name and payload for a writer's records in stored order."""
    query = (
        "SELECT id, record, event, payload FROM core.event "
        "WHERE record = ANY(%s) ORDER BY id"
        if core
        else "SELECT event_id, ref_id, event, payload FROM ref_events "
        "WHERE ref_id = ANY(%s) ORDER BY event_id"
    )
    return conn.execute(query, (ref_ids,)).fetchall()


def written_tags(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Id, namespace and value of a writer's unexpired tags."""
    return conn.execute(
        "SELECT rt.ref_id, t.namespace, t.value FROM ref_tags rt "
        "JOIN tags t USING (tag_id) WHERE rt.ref_id = ANY(%s) "
        "AND (rt.expires_at IS NULL OR rt.expires_at > now()) "
        "ORDER BY rt.ref_id, t.namespace, t.value",
        (ref_ids,),
    ).fetchall()


def written_links(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Source, relation and target of a writer's outgoing links."""
    return conn.execute(
        "SELECT src_ref_id, relation, dst_ref_id FROM links "
        "WHERE src_ref_id = ANY(%s) ORDER BY src_ref_id, relation, dst_ref_id",
        (ref_ids,),
    ).fetchall()


def written_pieces(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Chunk id, owner, kind, text and metadata in stored order, including retired."""
    return conn.execute(
        "SELECT chunk_id, ref_id, chunk_kind, text, meta FROM chunks "
        "WHERE ref_id = ANY(%s) ORDER BY ref_id, ord, chunk_id",
        (ref_ids,),
    ).fetchall()
