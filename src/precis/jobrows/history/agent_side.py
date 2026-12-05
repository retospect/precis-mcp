"""Job-row history agent_side SQL on the caller's connection and transaction."""

from typing import Any

from psycopg import Connection, Cursor


def latest_stage_job(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return ref_id, meta, status. Reads meta keys: idem_key.

    Decides: newest stage job of a key, from finished jobs; on an empty table: none (no newest stage job)
    """
    return conn.execute(
        "SELECT r.ref_id, r.meta, "
        "  (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
        "   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1) "
        "FROM refs r WHERE r.kind = 'job' AND r.retired_at IS NULL "
        "AND r.meta->>'idem_key' = %s ORDER BY r.ref_id DESC LIMIT 1",
        (idem_key,),
    ).fetchone()
