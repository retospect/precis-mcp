"""Pause-tag reads on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor


def pause_tags(
    conn: Connection | Cursor,
    *,
    ids: Sequence[int],
    doable_exclusion_sql: str,
    terminal_todo_statuses: Sequence[str],
) -> list[tuple[Any, ...]]:
    """Return ref_id, OPEN tag value, and whether STATUS is terminal.

    The caller supplies the shared exclusion clause using aliases ``t`` and
    ``rt``, and the terminal todo statuses to bind. Retired records return no rows.
    """
    return conn.execute(
        f"""
        SELECT r.ref_id, t.value, EXISTS (
            SELECT 1 FROM ref_tags xrt JOIN tags xt USING (tag_id)
             WHERE xrt.ref_id = r.ref_id
               AND xt.namespace = 'STATUS' AND xt.value = ANY(%s)
        ) AS terminal
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.ref_id = ANY(%s) AND r.retired_at IS NULL
           AND t.namespace = 'OPEN'
           AND {doable_exclusion_sql}
        """,
        (list(terminal_todo_statuses), list(ids)),
    ).fetchall()
