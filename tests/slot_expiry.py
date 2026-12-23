"""Age selected holds in the test database after normal positive-TTL admission."""

from typing import Any

from psycopg import Connection


def expire(conn: Connection[Any], *ids: int) -> None:
    result = conn.execute(
        "UPDATE resource_slot_holds SET expires_at=now()-interval '1 second' WHERE id=ANY(%s)",
        (list(ids),),
    )
    assert ids and result.rowcount == len(ids)
