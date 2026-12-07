"""Tags SQL on the caller's connection or cursor."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from psycopg import Connection, Cursor


def open_tags_of(
    conn: Connection[Any] | Cursor[Any],
    *,
    rt_ref_id_visibility_sql: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read OPEN tag values for the supplied visible records."""
    return conn.execute(
        f"""
            SELECT rt.ref_id, t.value
              FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = ANY(%s)
               AND {rt_ref_id_visibility_sql}
               AND t.namespace = 'OPEN'
            """,
        (ref_ids,),
    ).fetchall()


def remove_other_claims(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, holder: str
) -> None:
    """Remove claim tags belonging to holders other than the supplied holder."""
    conn.execute(
        "DELETE FROM ref_tags rt USING tags t"
        " WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s"
        "   AND t.namespace = 'OPEN'"
        "   AND t.value LIKE 'claimed-by:%%' AND t.value <> %s",
        (ref_id, holder),
    )


def extend_claim(
    conn: Connection[Any] | Cursor[Any], *, ttl_hours: int, ref_id: int, holder: str
) -> None:
    """Set the supplied holder's claim expiry relative to the current time."""
    conn.execute(
        "UPDATE ref_tags rt"
        "   SET expires_at = now() + make_interval(hours => %s)"
        "  FROM tags t"
        " WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s"
        "   AND t.namespace = 'OPEN' AND t.value = %s",
        (ttl_hours, ref_id, holder),
    )


def remove_claims(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove every claim tag on the supplied record."""
    conn.execute(
        "DELETE FROM ref_tags rt USING tags t"
        " WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s"
        "   AND t.namespace = 'OPEN'"
        "   AND t.value LIKE 'claimed-by:%%'",
        (ref_id,),
    )


def other_live_claim(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, holder: str
) -> tuple[Any, ...] | None:
    """Read one other holder's unexpired claim tag."""
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " WHERE rt.ref_id = %s AND t.namespace = 'OPEN'"
        "   AND t.value LIKE 'claimed-by:%%' AND t.value <> %s"
        "   AND rt.expires_at IS NOT NULL AND rt.expires_at > now()"
        " LIMIT 1",
        (ref_id, holder),
    ).fetchone()


def open_tags_with_visibility(
    conn: Connection[Any] | Cursor[Any],
    *,
    rt_ref_id_visibility_sql: str,
    ref_ids: list[int],
) -> list[tuple[Any, ...]]:
    """Read visible OPEN tag values for the supplied ids."""
    return conn.execute(
        f"""
            SELECT rt.ref_id, t.value
              FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = ANY(%s) AND t.namespace = 'OPEN'
               AND {rt_ref_id_visibility_sql}
            """,
        (ref_ids,),
    ).fetchall()


def live_claims_of(
    conn: Connection[Any] | Cursor[Any], *, fence_sql: str, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read visible record ids with an unexpired claim."""
    return conn.execute(
        "SELECT rt.ref_id FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id"
        " JOIN refs r ON r.ref_id = rt.ref_id"
        " WHERE rt.ref_id = ANY(%s) AND t.namespace = 'OPEN'"
        "   AND t.value LIKE 'claimed-by:%%'"
        "   AND rt.expires_at IS NOT NULL AND rt.expires_at > now()"
        f" AND {fence_sql}",
        (ref_ids,),
    ).fetchall()


def live_gripe_clusters(conn: Connection[Any] | Cursor[Any]) -> list[tuple[Any, ...]]:
    """Read cluster tag values on live gripes."""
    return conn.execute("""
                SELECT DISTINCT t.value FROM tags t
                  JOIN ref_tags rt ON rt.tag_id = t.tag_id
                  JOIN refs r ON r.ref_id = rt.ref_id
                 WHERE t.namespace = 'OPEN' AND t.value LIKE 'cluster:%%'
                   AND r.kind = 'gripe' AND r.retired_at IS NULL
                 ORDER BY t.value
                """).fetchall()


def remove_prefixed_open_and_disagreement(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, prefixes: list[str]
) -> None:
    """Remove matching open prefixes and the disagreement flag."""
    conn.execute(
        """
                DELETE FROM ref_tags rt USING tags t
                 WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s
                   AND ((t.namespace = 'OPEN'
                         AND split_part(t.value, ':', 1) = ANY(%s))
                     OR (t.namespace = 'FLAG' AND t.value = 'disagreement'))
                """,
        (ref_id, prefixes),
    )


def namespace_value_pairs(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read namespace and value pairs on a record."""
    return conn.execute(
        "SELECT t.namespace, t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = %s",
        (ref_id,),
    ).fetchall()


def fix_tag(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read one marker for an open or flag fix tag."""
    return conn.execute(
        """
                SELECT 1 FROM ref_tags rt
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE rt.ref_id = %s AND t.namespace IN ('OPEN', 'FLAG')
                   AND t.value LIKE 'fix:%%'
                 LIMIT 1
                """,
        (ref_id,),
    ).fetchone()


def held_records_with_open_tag(
    conn: Connection[Any] | Cursor[Any], *, member_tag: str
) -> list[tuple[Any, ...]]:
    """Read held record ids carrying the supplied open tag."""
    return conn.execute(
        """
            SELECT rt.ref_id FROM ref_tags rt
              JOIN tags t ON t.tag_id = rt.tag_id
              JOIN ref_tags st ON st.ref_id = rt.ref_id
              JOIN tags s ON s.tag_id = st.tag_id
                         AND s.namespace = 'STATUS' AND s.value = 'held'
             WHERE t.namespace = 'OPEN' AND t.value = %s
            """,
        (member_tag,),
    ).fetchall()


def remove_ruling_asks(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> None:
    """Remove open ruling-ask tags from the supplied records."""
    conn.execute(
        """
                        DELETE FROM ref_tags rt
                         USING tags t
                         WHERE rt.tag_id = t.tag_id
                           AND t.namespace = 'OPEN' AND t.value = 'reto:ask'
                           AND rt.ref_id = ANY(%s)
                        """,
        (ref_ids,),
    )


def gripe_not_closed_sql() -> str:
    """Build the unexpired terminal-status and hold exclusions for alias g."""
    return (
        "AND NOT EXISTS ("
        "SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = g.ref_id AND t.namespace = 'STATUS' "
        "AND t.value = ANY(%s) "
        "AND (rt.expires_at IS NULL OR rt.expires_at > now())) "
        "AND NOT EXISTS ("
        "SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = g.ref_id AND t.namespace = 'OPEN' "
        "AND t.value = %s "
        "AND (rt.expires_at IS NULL OR rt.expires_at > now()))"
    )


def matching_other_open_values(
    conn: Connection[Any] | Cursor[Any], *, pattern: str, excluded_value: str
) -> list[tuple[Any, ...]]:
    """Read matching OPEN tag values other than the supplied value."""
    return conn.execute(
        "SELECT DISTINCT t.value FROM tags t "
        "WHERE t.namespace = 'OPEN' AND t.value LIKE %s "
        "AND t.value <> %s",
        (pattern, excluded_value),
    ).fetchall()


def release_waiver_sql(*, tag_prefix: str, meta_key: str) -> str:
    """Build the release-waiver tag and metadata predicate."""
    return (
        "(EXISTS (SELECT 1 FROM ref_tags wt JOIN tags w ON w.tag_id = wt.tag_id "
        "WHERE wt.ref_id = r.ref_id AND w.namespace IN ('OPEN', 'FLAG') "
        f"AND w.value LIKE '{tag_prefix}%%') "
        f"AND jsonb_typeof(r.meta->'{meta_key}') = 'object')"
    )


def ci_signature_sql(*, tag_values_sql: str) -> str:
    """Build the predicate for the supplied CI signature tag values."""
    return (
        "EXISTS (SELECT 1 FROM ref_tags ct JOIN tags cg ON cg.tag_id = ct.tag_id "
        "WHERE ct.ref_id = r.ref_id AND cg.namespace IN ('OPEN', 'FLAG') "
        "AND cg.value IN (" + tag_values_sql + "))"
    )


def matching_open_values(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, pattern: str
) -> list[tuple[Any, ...]]:
    """Read a record's OPEN tag values matching the supplied pattern."""
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'OPEN' AND t.value LIKE %s",
        (ref_id, pattern),
    ).fetchall()


def open_value_marker(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, value: str
) -> tuple[Any, ...] | None:
    """Read a marker for the supplied OPEN tag value."""
    return conn.execute(
        "SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'OPEN' "
        "AND t.value = %s LIMIT 1",
        (ref_id, value),
    ).fetchone()


def ruling_ask_sql() -> str:
    """Build the ruling-ask OPEN tag predicate."""
    return """EXISTS (
        SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
         WHERE rt.ref_id = r.ref_id AND t.namespace = 'OPEN'
           AND (t.value = 'ask-user' OR t.value LIKE 'ask-user:%%'
                OR t.value IN ('needs:ruling', 'for-reto:ruling'))
    )"""


def ordered_matching_open_tags(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int], pattern: str
) -> list[tuple[Any, ...]]:
    """Read matching open tags in record and value order."""
    return conn.execute(
        """
            SELECT rt.ref_id, t.value FROM ref_tags rt
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE rt.ref_id = ANY(%s)
               AND t.namespace = 'OPEN' AND t.value LIKE %s
             ORDER BY rt.ref_id, t.value
            """,
        (ref_ids, pattern),
    ).fetchall()


def open_and_status_pairs(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read a record's OPEN and STATUS namespace-value pairs."""
    return conn.execute(
        "SELECT t.namespace, t.value FROM ref_tags rt "
        "JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace IN ('OPEN', 'STATUS')",
        (ref_id,),
    ).fetchall()


def live_gripe_with_signature(
    conn: Connection[Any] | Cursor[Any],
    *,
    signature_tag: str,
    terminal_statuses: list[str],
) -> tuple[Any, ...] | None:
    """Read the first live nonterminal gripe carrying a signature tag."""
    return conn.execute(
        """
        SELECT g.ref_id FROM refs g
         WHERE g.kind = 'gripe' AND g.retired_at IS NULL
           AND EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = g.ref_id AND t.namespace = 'OPEN'
                          AND t.value = %s)
           AND COALESCE(
                 (SELECT s.value FROM ref_tags rs
                    JOIN tags s ON s.tag_id = rs.tag_id
                   WHERE rs.ref_id = g.ref_id AND s.namespace = 'STATUS'
                   LIMIT 1),
                 'open') <> ALL(%s)
         ORDER BY g.ref_id LIMIT 1
        """,
        (signature_tag, terminal_statuses),
    ).fetchone()


def latest_unexpired_claim(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, now: datetime
) -> tuple[Any, ...] | None:
    """Read the claim tag with the latest expiry after the supplied time."""
    return conn.execute(
        """
            SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id)
             WHERE rt.ref_id = %s AND t.namespace = 'OPEN'
               AND t.value LIKE 'claimed-by:%%'
               AND rt.expires_at IS NOT NULL AND rt.expires_at > %s
             ORDER BY rt.expires_at DESC LIMIT 1
            """,
        (ref_id, now),
    ).fetchone()


def review_rescue_tag_at(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, tag_at: datetime
) -> tuple[Any, ...] | None:
    """Read a marker for the review rescue tag at its supplied creation time."""
    return conn.execute(
        """
        SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = %s AND rt.created_at = %s
           AND t.namespace = 'OPEN' AND t.value = 'rescue:review'
        """,
        (ref_id, tag_at),
    ).fetchone()


#: This run's 1-based attempt ordinal: one open ``attempt:<n>`` tag
#: stands per prior burned attempt, so the current run is max(n) + 1.
def next_attempt(
    conn: Connection[Any] | Cursor[Any], *, todo_id: int
) -> tuple[Any, ...] | None:
    """Read the next attempt ordinal from a todo's open attempt tags."""
    return conn.execute(
        """
SELECT COALESCE(max(substring(t.value from 'attempt:(\\d+)')::int), 0) + 1
  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
 WHERE rt.ref_id = %s AND t.namespace = 'OPEN' AND t.value ~ '^attempt:\\d+$'
""",
        (todo_id,),
    ).fetchone()


def open_tag_exclusion_sql(*, exclusion_clause_sql: str) -> str:
    """Build the open-tag exclusion predicate for alias r."""
    return f"""
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'OPEN'
                    AND {exclusion_clause_sql}
               )"""


def no_other_hold_sql() -> str:
    """Build the exclusion of other hold tags for aliases r and t."""
    return """
           AND NOT EXISTS (
               SELECT 1 FROM ref_tags ht JOIN tags h ON h.tag_id = ht.tag_id
                WHERE ht.ref_id = r.ref_id AND h.namespace = 'OPEN'
                  AND h.value <> t.value
                  AND (h.value = 'halt' OR h.value LIKE 'halt:%%'
                       OR h.value = 'ask-user' OR h.value LIKE 'ask-user:%%'
                       OR h.value LIKE 'waiting-for:%%' OR h.value LIKE 'child-failed:%%')
           )
        """


def open_value(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, value: str
) -> tuple[Any, ...] | None:
    """Read a marker for the supplied open tag value without a row limit."""
    return conn.execute(
        "SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
        "WHERE rt.ref_id = %s AND t.namespace = 'OPEN' AND t.value = %s",
        (ref_id, value),
    ).fetchone()


def halt_values(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> list[tuple[Any, ...]]:
    """Read a record's open halt tags."""
    return conn.execute(
        "SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "WHERE rt.ref_id = %s AND t.namespace = 'OPEN' "
        "AND (t.value = 'halt' OR t.value LIKE 'halt:%%')",
        (ref_id,),
    ).fetchall()


def remove_waiting_for(conn: Connection[Any] | Cursor[Any], *, ref_id: int) -> None:
    """Remove a record's open waiting-for tags."""
    conn.execute(
        "DELETE FROM ref_tags rt USING tags t"
        " WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s"
        "   AND t.namespace = 'OPEN' AND t.value LIKE 'waiting-for:%%'",
        (ref_id,),
    )
