"""Identity SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


def kind_and_retired(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's kind and retirement timestamp."""
    return conn.execute(
        "SELECT kind, retired_at FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()


def parent_kind_and_retired(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int
) -> tuple[Any, ...] | None:
    """Read a todo parent's kind and retirement timestamp."""
    return conn.execute(
        "SELECT kind, retired_at FROM refs WHERE ref_id = %s", (parent_id,)
    ).fetchone()


def priorities_of(
    conn: Connection[Any] | Cursor[Any], *, refs_visibility_sql: str, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read priorities for the supplied visible records."""
    return conn.execute(
        "SELECT ref_id, prio FROM refs WHERE ref_id = ANY(%s) AND "
        + refs_visibility_sql,
        (ref_ids,),
    ).fetchall()


def parent_record_identity(
    conn: Connection[Any] | Cursor[Any], *, parent_id: int
) -> tuple[Any, ...] | None:
    """Read a polymorphic parent's kind and retirement timestamp."""
    return conn.execute(
        "SELECT kind, retired_at FROM refs WHERE ref_id = %s",
        (parent_id,),
    ).fetchone()


def live_title_of(
    conn: Connection[Any] | Cursor[Any],
    *,
    refs_visibility_sql: str,
    parent_id: int | None,
) -> tuple[Any, ...] | None:
    """Read a visible, nonretired record's id and title."""
    return conn.execute(
        "SELECT ref_id, title FROM refs WHERE ref_id = %s AND retired_at IS NULL AND "
        + refs_visibility_sql,
        (parent_id,),
    ).fetchone()


def live_quest_ids(
    conn: Connection[Any] | Cursor[Any], *, refs_visibility_sql: str, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read the visible, nonretired quest ids among the supplied records."""
    return conn.execute(
        "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) "
        "AND kind = 'quest' AND retired_at IS NULL AND " + refs_visibility_sql,
        (ref_ids,),
    ).fetchall()


def live_todo_records(
    conn: Connection[Any] | Cursor[Any], *, refs_visibility_sql: str, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read identity, metadata and timestamps of visible, nonretired todos."""
    return conn.execute(
        f"""
            SELECT ref_id, parent_id, kind, title, meta, created_at, updated_at
              FROM refs
             WHERE ref_id = ANY(%s) AND kind = 'todo' AND retired_at IS NULL
               AND {refs_visibility_sql}
            """,
        (ref_ids,),
    ).fetchall()


def live_memory(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a marker for a live memory."""
    return conn.execute(
        "SELECT 1 FROM refs WHERE ref_id = %s AND kind = 'memory' "
        "AND retired_at IS NULL",
        (ref_id,),
    ).fetchone()


def kind_slugs(conn: Connection[Any] | Cursor[Any]) -> list[tuple[Any, ...]]:
    """Read the registered kind slugs."""
    return conn.execute("SELECT slug FROM kinds").fetchall()


def set_title(conn: Connection[Any] | Cursor[Any], *, title: str, ref_id: int) -> None:
    """Set a record's title."""
    conn.execute("UPDATE refs SET title = %s WHERE ref_id = %s", (title, ref_id))


def title(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's title."""
    return conn.execute(
        "SELECT title FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()


def parent_id(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's parent id."""
    return conn.execute(
        "SELECT parent_id FROM refs WHERE ref_id = %s", (ref_id,)
    ).fetchone()


def priority(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int
) -> tuple[Any, ...] | None:
    """Read a record's priority."""
    return conn.execute(
        "SELECT prio FROM refs WHERE ref_id = %s",
        (ref_id,),
    ).fetchone()
