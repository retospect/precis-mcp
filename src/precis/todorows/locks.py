"""Lock SQL on the caller's connection or cursor."""

from __future__ import annotations

from typing import Any

from psycopg import Connection, Cursor


def lock_records_in_order(
    conn: Connection[Any] | Cursor[Any], *, ref_ids: list[int]
) -> None:
    """Lock the supplied records in ascending id order."""
    conn.execute(
        "SELECT ref_id FROM refs WHERE ref_id = ANY(%s) ORDER BY ref_id FOR UPDATE",
        (ref_ids,),
    )


def claimed_open_meta_and_priority(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, claim_stamp: str
) -> tuple[Any, ...] | None:
    """Lock and recheck an open record with the supplied claim stamp."""
    return conn.execute(
        """
                SELECT r.meta, r.prio FROM refs r
                 WHERE r.ref_id = %s AND r.retired_at IS NULL
                   AND r.meta->'pipeline'->>'claimed_at' = %s
                   AND EXISTS (SELECT 1 FROM ref_tags rt
                                 JOIN tags t ON t.tag_id = rt.tag_id
                                WHERE rt.ref_id = r.ref_id
                                  AND t.namespace = 'STATUS'
                                  AND t.value = 'open')
                 FOR UPDATE
                """,
        (ref_id, claim_stamp),
    ).fetchone()


def claimed_meta_in_statuses(
    conn: Connection[Any] | Cursor[Any],
    *,
    ref_id: int,
    claim_stamp: str,
    statuses: list[str],
) -> tuple[Any, ...] | None:
    """Lock and recheck a claim stamp within the supplied status cohort."""
    return conn.execute(
        """
                SELECT r.meta FROM refs r
                 WHERE r.ref_id = %s AND r.retired_at IS NULL
                   AND r.meta->'pipeline'->>'claimed_at' = %s
                   AND EXISTS (SELECT 1 FROM ref_tags rt
                                 JOIN tags t ON t.tag_id = rt.tag_id
                                WHERE rt.ref_id = r.ref_id
                                  AND t.namespace = 'STATUS'
                                  AND t.value = ANY(%s))
                 FOR UPDATE
                """,
        (ref_id, claim_stamp, statuses),
    ).fetchone()


def claimed_meta(
    conn: Connection[Any] | Cursor[Any], *, ref_id: int, claim_stamp: str
) -> tuple[Any, ...] | None:
    """Lock and recheck a live record's claim stamp."""
    return conn.execute(
        """
                    SELECT r.meta FROM refs r
                     WHERE r.ref_id = %s AND r.retired_at IS NULL
                       AND r.meta->'pipeline'->>'claimed_at' = %s
                     FOR UPDATE
                    """,
        (ref_id, claim_stamp),
    ).fetchone()
