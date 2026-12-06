"""Job-row history other_kinds SQL on the caller's connection and transaction."""

from collections.abc import Sequence
from typing import Any

from psycopg import Connection, Cursor


def draft_refresh_key_exists(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return one when the refresh key exists. Reads meta idem_key.

    Decides: refresh already minted for a key, from finished jobs; on an empty table: minted again once
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'idem_key' = %s LIMIT 1",
        (idem_key,),
    ).fetchone()


def materializer_latest_ended(
    conn: Connection | Cursor,
    *,
    params: Sequence[Any],
    targeted_embed_sql: str,
    pass_clause: str,
) -> tuple[Any, ...] | None:
    """Return status and status created_at. Reads meta job_type and the supplied pass and targeted-embed predicates; also reads ref_tags and tags. Parameters retain the caller's variable fragment order.

    Decides: cooldown after a failed run, from finished jobs; on an empty table: none
    """
    return conn.execute(
        f"""
            SELECT t.value, rt.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'job' AND r.retired_at IS NULL
               AND r.meta->>'job_type' = %s
               {pass_clause}
               AND NOT {targeted_embed_sql}
               AND t.namespace = 'STATUS'
               AND t.value = ANY(%s)
             ORDER BY rt.created_at DESC
             LIMIT 1
            """,
        params,
    ).fetchone()


def materializer_key_exists(
    conn: Connection | Cursor, *, idem_key: str
) -> tuple[Any, ...] | None:
    """Return one when the materializer key exists. Reads meta idem_key.

    Decides: already minted for a key, from finished jobs; on an empty table: minted again once
    """
    return conn.execute(
        "SELECT 1 FROM refs WHERE kind = 'job' AND retired_at IS NULL "
        "AND meta->>'idem_key' = %s LIMIT 1",
        (idem_key,),
    ).fetchone()


def failed_garden_parent(
    conn: Connection | Cursor, *, job_id: int
) -> tuple[Any, ...] | None:
    """Return parent_id and prio for the failed garden job. Reads no meta keys."""
    return conn.execute(
        "SELECT parent_id, prio FROM refs WHERE ref_id = %s",
        (job_id,),
    ).fetchone()
