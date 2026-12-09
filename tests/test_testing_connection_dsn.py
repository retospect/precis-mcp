"""precis.testing.db.connection_dsn reaches the same database, password included (gr8888276)."""

from __future__ import annotations

from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict

from precis.testing.db import connection_dsn


def test_connection_dsn_keeps_the_password_and_the_database(
    content_db: psycopg.Connection[Any],
) -> None:
    dsn = connection_dsn(content_db)
    # info.dsn drops the password; the helper must carry whatever was used.
    assert conninfo_to_dict(dsn).get("password") == content_db.info.password
    with psycopg.connect(dsn, connect_timeout=5) as second:
        row = second.execute("SELECT current_database()").fetchone()
    assert row == (content_db.info.dbname,)
