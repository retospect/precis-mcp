"""Reads of the old tables that only ``scripts/todorows-diff`` uses.

They explain a difference between an old reader and its core form; they
answer nothing for the factory and go when the old tables go.
"""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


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
