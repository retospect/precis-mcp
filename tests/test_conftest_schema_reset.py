"""The between-test reset covers every user schema, not ``public`` by name.

A module that keeps its tables in its own PostgreSQL schema must be reset
like ``public``: the truncate leaves no row behind and the drop leaves no
schema behind. ``vault`` keeps the treatment it had while the helpers named
``public`` literally — neither helper touches it.
"""

from __future__ import annotations

from collections.abc import Iterator

import psycopg
import pytest

import precis.testing.db as conftest
from precis.store import Store

#: A schema no migration creates, standing in for a future module's own.
EXTRA = "prep_module_schema"

#: ``vault.events.name`` of the row that must survive the truncate.
PROBE = "prep-schema-reset-probe"


def _scalar(conn: psycopg.Connection, query: str) -> object:
    row = conn.execute(query).fetchone()
    assert row is not None
    return row[0]


def _create_extra_schema(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {EXTRA} CASCADE")
        conn.execute(f"CREATE SCHEMA {EXTRA}")
        conn.execute(
            f"CREATE TABLE {EXTRA}.items "
            "(id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY, v text)"
        )
        conn.execute(f"CREATE TABLE {EXTRA}.seed (v text)")
        conn.execute(f"CREATE VIEW {EXTRA}.items_v AS SELECT v FROM {EXTRA}.items")
        conn.execute(
            f"CREATE FUNCTION {EXTRA}.one() RETURNS integer LANGUAGE sql AS 'SELECT 1'"
        )
        conn.execute(f"INSERT INTO {EXTRA}.items (v) VALUES ('leaked')")
        conn.execute(f"INSERT INTO {EXTRA}.seed (v) VALUES ('kept')")


@pytest.fixture
def extra_schema(store: Store) -> Iterator[str]:
    """The session clone plus a non-``public`` schema holding one row."""
    dsn = conftest._active_dsn()
    _create_extra_schema(dsn)
    try:
        yield dsn
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {EXTRA} CASCADE")


@pytest.mark.db
def test_truncate_empties_a_non_public_schema(
    extra_schema: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No row survives in a schema the catalog lists, the identity restarts,
    and a ``schema.table`` preserve entry keeps a seeded table."""
    dsn = extra_schema
    monkeypatch.setattr(
        conftest,
        "_PRESERVE_TABLES",
        conftest._PRESERVE_TABLES | {f"{EXTRA}.seed"},
    )
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO vault.events (who, verb, name) VALUES ('test', 'set', %s)",
            (PROBE,),
        )
        vault_before = _scalar(conn, "SELECT count(*) FROM vault.events")
        kinds_before = _scalar(conn, "SELECT count(*) FROM public.kinds")
    try:
        conftest._truncate_data_tables(dsn)

        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _scalar(conn, f"SELECT count(*) FROM {EXTRA}.items") == 0
            assert _scalar(conn, f"SELECT count(*) FROM {EXTRA}.seed") == 1
            conn.execute(f"INSERT INTO {EXTRA}.items (v) VALUES ('next')")
            assert _scalar(conn, f"SELECT max(id) FROM {EXTRA}.items") == 1
            # Unchanged treatment: seeded public vocabulary and vault survive.
            assert _scalar(conn, "SELECT count(*) FROM public.kinds") == kinds_before
            assert _scalar(conn, "SELECT count(*) FROM vault.events") == vault_before
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DELETE FROM vault.events WHERE name = %s", (PROBE,))


@pytest.mark.db
def test_drop_removes_a_non_public_schema(fresh_db: str) -> None:
    """The drop helper leaves no trace of a non-``public`` schema, keeps
    ``public`` (emptied) and leaves ``vault`` exactly as it found it."""
    dsn = fresh_db
    _create_extra_schema(dsn)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE TABLE public.prep_leftover (v text)")
        vault_before = _scalar(conn, "SELECT to_regnamespace('vault') IS NOT NULL")
        vault_tables_before = _scalar(
            conn, "SELECT count(*) FROM pg_tables WHERE schemaname = 'vault'"
        )
        extensions_before = conn.execute(
            "SELECT extname FROM pg_extension ORDER BY extname"
        ).fetchall()
    try:
        conftest._drop_all_public_objects(dsn)

        with psycopg.connect(dsn, autocommit=True) as conn:
            assert _scalar(conn, f"SELECT to_regnamespace('{EXTRA}') IS NULL")
            assert _scalar(conn, "SELECT to_regnamespace('public') IS NOT NULL")
            assert _scalar(conn, "SELECT to_regclass('public.prep_leftover') IS NULL")
            assert (
                _scalar(conn, "SELECT to_regnamespace('vault') IS NOT NULL")
                == vault_before
            )
            assert (
                _scalar(
                    conn, "SELECT count(*) FROM pg_tables WHERE schemaname = 'vault'"
                )
                == vault_tables_before
            )
            assert (
                conn.execute(
                    "SELECT extname FROM pg_extension ORDER BY extname"
                ).fetchall()
                == extensions_before
            )
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f"DROP SCHEMA IF EXISTS {EXTRA} CASCADE")
