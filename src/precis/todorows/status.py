"""Status SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb


def statuses_of(
    conn: Connection[Any] | Cursor[Any],
    *,
    rt_ref_id_visibility_sql: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read STATUS values for the supplied visible records."""
    return conn.execute(
        f"""
            SELECT rt.ref_id, t.value
              FROM ref_tags rt
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = ANY(%s)
               AND {rt_ref_id_visibility_sql}
               AND t.namespace = 'STATUS'
            """,
        (ref_ids,),
    ).fetchall()


def status_matches_sql() -> str:
    """Match alias r's STATUS against an array, defaulting to open."""
    return (
        "COALESCE("
        "(SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),"
        " 'open') = ANY(%s)"
    )


def status_excludes_sql() -> str:
    """Exclude an array of STATUS values for alias r, defaulting to open."""
    return (
        "COALESCE("
        "(SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),"
        " 'open') <> ALL(%s)"
    )


def open_blocker_sql(*, blocker_terminal_sql: str) -> str:
    """Build the live, nonterminal blocked-by predicate for aliases l and b."""
    return f"""l.src_ref_id = ANY(%s) AND l.relation = 'blocked-by'
              AND b.retired_at IS NULL
              AND NOT EXISTS (
                SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                  AND t.value IN {blocker_terminal_sql})"""


def live_gripe_terminal_flags(
    conn: Connection[Any] | Cursor[Any],
    *,
    terminal_statuses: list[str],
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read terminal-status flags for live gripe keepers."""
    return conn.execute(
        "SELECT r.ref_id, EXISTS(SELECT 1 FROM ref_tags rt "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
        "AND t.value = ANY(%s)) FROM refs r "
        "WHERE r.ref_id = ANY(%s) AND r.kind = 'gripe' "
        "AND r.retired_at IS NULL",
        (terminal_statuses, ref_ids),
    ).fetchall()


def gripe_awaiting_ruling(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, settled_statuses: list[str]
) -> tuple[Any, ...] | None:
    """Read a marker for an unsettled live gripe carrying its ask tag."""
    return conn.execute(
        """
            SELECT 1 FROM refs r
             WHERE r.ref_id = %s AND r.kind = 'gripe' AND r.retired_at IS NULL
               AND EXISTS (SELECT 1 FROM ref_tags rt
                             JOIN tags t ON t.tag_id = rt.tag_id
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
                              AND t.value = 'reto:ask')
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt
                        JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open'
                   ) <> ALL(%s)
            """,
        (ref_id, settled_statuses),
    ).fetchone()


def status_and_hidden_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's STATUS and hidden comment ordinals."""
    return conn.execute(
        "SELECT (SELECT t.value FROM ref_tags rt JOIN tags t "
        "ON t.tag_id = rt.tag_id WHERE rt.ref_id = r.ref_id "
        "AND t.namespace = 'STATUS' LIMIT 1), "
        "COALESCE(r.meta->'hidden_comments', '[]'::jsonb) "
        "FROM refs r WHERE r.ref_id = %s",
        (ref_id,),
    ).fetchone()


def status_value(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's first STATUS value."""
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t "
        "ON t.tag_id = rt.tag_id WHERE rt.ref_id = %s "
        "AND t.namespace = 'STATUS' LIMIT 1",
        (ref_id,),
    ).fetchone()


def open_ruling_ask_sql(*, terminal_sql: str, ask_tag_sql: str) -> str:
    """Build the unresolved, nonterminal ruling-ask predicate."""
    return f"""r.kind = 'todo' AND r.resolved_at IS NULL
    AND NOT EXISTS (
        SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
         WHERE rt.ref_id = r.ref_id AND
               ((t.namespace = 'STATUS' AND t.value IN {terminal_sql})
                OR (t.namespace = 'OPEN'
                    AND t.value IN ('asks-triage:routed', 'asks-triage:resolved')))
    ) AND {ask_tag_sql}"""


def status_pairs(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read record ids and their STATUS values."""
    return conn.execute(
        """
        SELECT rt.ref_id, t.value
          FROM ref_tags rt
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE rt.ref_id = ANY(%s) AND t.namespace = 'STATUS'
        """,
        (ref_ids,),
    ).fetchall()


def live_nonterminal_todo(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_ids: list[int],
    terminal_statuses: list[str],
) -> tuple[Any, ...] | None:
    """Read a marker for a live nonterminal todo among the supplied ids."""
    return conn.execute(
        """
        SELECT 1 FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL AND r.ref_id = ANY(%s)
           AND NOT EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                              AND t.value = ANY(%s))
         LIMIT 1
        """,
        (ref_ids, terminal_statuses),
    ).fetchone()


#: ``STATUS:done`` parts of ``%(parts)s`` (a jsonb array of ids) — the
#: parts that are live and done; a split source closes when it is all of them.
def done_todo_parts_count(
    conn: Connection[Any] | Cursor[Any], *, parts: list[int]
) -> tuple[Any, ...] | None:
    """Count live done todos among the supplied JSON part ids."""
    return conn.execute(
        """
    SELECT count(*) FROM refs c
     WHERE c.kind = 'todo' AND c.retired_at IS NULL
       AND c.ref_id::text IN (SELECT jsonb_array_elements_text(%(parts)s))
       AND EXISTS (SELECT 1 FROM ref_tags ct JOIN tags t USING (tag_id)
                    WHERE ct.ref_id = c.ref_id AND t.namespace = 'STATUS'
                      AND t.value = 'done')
""",
        {"parts": Jsonb(parts)},
    ).fetchone()


def first_status(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's first STATUS value."""
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = %s AND t.namespace = 'STATUS' LIMIT 1",
        (ref_id,),
    ).fetchone()


def title_and_status(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's title and first status, defaulting to open."""
    return conn.execute(
        "SELECT title, COALESCE((SELECT t.value FROM ref_tags rt "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'STATUS' LIMIT 1), 'open') "
        "FROM refs WHERE ref_id = %s",
        (ref_id, ref_id),
    ).fetchone()


def paused_record_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> tuple[Any, ...] | None:
    """Read a marker for any live paused record among the supplied ids."""
    return conn.execute(
        """
            SELECT 1 FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t USING (tag_id)
             WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
               AND t.namespace = 'STATUS' AND t.value = 'paused' LIMIT 1
            """,
        (ref_ids,),
    ).fetchone()


def live_record_statuses(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read live record ids and their status, defaulting to open."""
    return conn.execute(
        """
            SELECT r.ref_id,
                   COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                       LIMIT 1),
                     'open')
              FROM refs r
             WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
            """,
        (ref_ids,),
    ).fetchall()


def status_write_identities(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read STATUS values with writer identity and creation time."""
    return conn.execute(
        "SELECT t.value, rt.set_by, rt.created_at, rt.principal FROM ref_tags rt "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'STATUS'",
        (ref_id,),
    ).fetchall()


def namespace_value(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, namespace: str
) -> tuple[Any, ...] | None:
    """Read a record's first value in the supplied tag namespace."""
    return conn.execute(
        """
        SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = %s
           AND t.namespace = %s
         LIMIT 1
        """,
        (ref_id, namespace),
    ).fetchone()


def status_with_default_sql(*, alias: str) -> str:
    """Build the first STATUS value expression, defaulting to open."""
    return (
        "COALESCE("
        "(SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        f"WHERE rt.ref_id = {alias}.ref_id AND t.namespace = 'STATUS' LIMIT 1),"
        " 'open')"
    )
