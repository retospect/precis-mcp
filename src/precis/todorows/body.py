"""Body SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


def landed_comments(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> list[tuple[Any, ...]]:
    """Read live todo comments beginning with the landed marker in chunk order."""
    return conn.execute(
        "SELECT c.ref_id, c.text FROM chunks c "
        "WHERE c.ref_id = ANY(%s) AND c.chunk_kind = 'todo_comment' "
        "AND c.retired_at IS NULL AND c.text LIKE 'landed:%%' "
        "ORDER BY c.ref_id, c.ord",
        (ref_ids,),
    ).fetchall()
