"""The core-kind kit proves what it says: the old layout is closed from the boot on.

A proof that boots first and closes the old tables afterwards lets a read at
boot through. These tests make such a read happen and require the kit to fail.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import psycopg
import pytest

import precis.content as api
from precis.content import registry
from precis.store import Store
from precis.testing.content import (
    OLD_TABLES,
    RecordingConnection,
    assert_no_old_tables,
    old_tables_named,
    recording_content,
    seed_memory,
    served_copied,
)

#: Any core kind serves: these tests are about the kit, not about a kind.
KIND = sorted(registry.entries())[0]

# The table name is filled in, so no statement on an old table is written here.
NAMED = [
    "SELECT 1 FROM {}",
    "SELECT 1 FROM public.{}",
    'SELECT 1 FROM "public"."{}"',
    'SELECT 1 FROM "{}"',
    "SELECT 1 FROM PUBLIC.{} AS t",
    "SELECT 1 FROM core.record r, {} t WHERE true",
    "SELECT 1 FROM core.record AS r, public.{} WHERE true",
    "SELECT 1 FROM core.record r JOIN {} t ON true",
    "SELECT 1 FROM ONLY {}",
    "INSERT INTO {} (x) VALUES (1)",
    "UPDATE {} SET x = 1",
    "UPDATE ONLY public.{} SET x = 1",
    "DELETE FROM {} WHERE true",
    "TRUNCATE {}",
    "TRUNCATE TABLE core.work, {}",
    "ALTER TABLE IF EXISTS {} ADD COLUMN x int",
    "COPY {} FROM STDIN",
    "WITH x AS (SELECT 1 FROM {}) SELECT * FROM x",
    "SELECT 1 /* a comment */ FROM -- another\n {}",
]
NOT_NAMED = [
    "SELECT {} FROM core.record",
    "SELECT r.{} FROM core.record r",
    "SELECT 1 FROM core.{}",
    "SELECT 1 FROM core.record AS {}",
    "SELECT array_agg(t) AS {} FROM core.tagging t",
    "WITH {} AS (SELECT 1) SELECT * FROM {}",
    "WITH a AS (SELECT 1), {} AS MATERIALIZED (SELECT 2) SELECT * FROM a, {}",
    "SELECT 1 FROM core.record WHERE old IS DISTINCT FROM {}",
    "SELECT 'FROM {}' FROM core.record",
    "SELECT 1 FROM core.record -- FROM {}",
    "SELECT 1 FROM core.record /* JOIN {} */",
    "SELECT $$ FROM {} $$ FROM core.record",
    "INSERT INTO core.record ({}) VALUES (1) ON CONFLICT DO UPDATE SET {} = 1",
    "SELECT 1 FROM core.record FOR UPDATE",
]


@pytest.mark.parametrize("table", OLD_TABLES)
@pytest.mark.parametrize("template", NAMED)
def test_a_statement_on_an_old_table_is_seen(template: str, table: str) -> None:
    """Review repro: ``SELECT 1 FROM tags`` and ``SELECT 1 FROM "public"."links"``
    both passed the recorder's check."""
    statement = template.format(table)
    assert old_tables_named(statement) == [table], statement
    with pytest.raises(AssertionError):
        assert_no_old_tables(["SELECT 1 FROM core.record", statement])


@pytest.mark.parametrize("word", ["tags", "links"])
@pytest.mark.parametrize("template", NOT_NAMED)
def test_an_ordinary_word_in_core_sql_is_not_an_old_table(
    template: str, word: str
) -> None:
    statement = template.format(word, word)
    assert old_tables_named(statement) == [], statement
    assert_no_old_tables([statement])


def _at_boot(monkeypatch: pytest.MonkeyPatch, act: Callable[[Store], None]) -> None:
    """Make every boot do ``act`` first, where boot asks whether it is copied."""
    real = api.is_copied

    def is_copied(store: Store) -> bool:
        act(store)
        return real(store)

    monkeypatch.setattr(api, "is_copied", is_copied)


@pytest.mark.db
@pytest.mark.parametrize(
    "template", ["SELECT 1 FROM public.{} LIMIT 1", "SELECT 1 FROM {} LIMIT 1"]
)
def test_a_read_of_an_old_table_at_boot_fails_the_proof(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    template: str,
) -> None:
    """Review repro: the kit booted with the old tables in place and closed
    them afterwards, so this read succeeded and the proof passed."""

    def read(store: Store) -> None:
        with store.pool.connection() as connection:
            connection.execute(template.format("refs"))

    _at_boot(monkeypatch, read)
    with pytest.raises(psycopg.errors.UndefinedTable):
        with served_copied(KIND, store, content_db):
            pytest.fail("the boot read an old table and the kit let it")


@pytest.mark.db
@pytest.mark.parametrize(
    "template",
    [
        "SELECT 1 FROM public.{} LIMIT 1",
        "SELECT 1 FROM {} LIMIT 1",
        'SELECT 1 FROM "public"."{}" LIMIT 1',
    ],
)
@pytest.mark.parametrize("table", ["refs", "tags", "links"])
def test_a_boot_read_that_swallows_its_error_is_still_on_the_record(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    template: str,
    table: str,
) -> None:
    """The rename makes the read fail; code that catches the failure would
    hide it. The statements are kept from the boot on, so the check sees it."""
    statement = template.format(table)

    def read(store: Store) -> None:
        with store.pool.connection() as connection:
            try:
                with connection.transaction():
                    connection.execute(statement)
            except psycopg.Error:
                pass

    _at_boot(monkeypatch, read)
    with served_copied(KIND, store, content_db) as (_, recording):
        assert statement in recording.statements
        with pytest.raises(AssertionError):
            assert_no_old_tables(recording.statements)


@pytest.mark.db
def test_an_old_store_door_at_boot_fails_the_proof(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def read(store: Store) -> None:
        store.get_ref(kind=KIND, id=1)

    _at_boot(monkeypatch, read)
    with pytest.raises(AssertionError, match="old store call get_ref"):
        with served_copied(KIND, store, content_db):
            pytest.fail("the boot used an old Store door and the kit let it")


@pytest.mark.db
def test_a_clean_boot_and_read_leave_no_statement_on_an_old_table(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    with served_copied(KIND, store, content_db) as (runtime, recording):
        booted = list(recording.statements)
        assert booted, "the boot sent no statement: nothing was recorded"
        body, failed = runtime.dispatch_with_status(
            "search", {"kind": KIND, "q": "nothing stored", "mode": "words"}
        )
        assert not failed, body
        assert recording.statements[: len(booted)] == booted
        assert len(recording.statements) > len(booted)
        assert_no_old_tables(recording.statements)


@pytest.mark.db
def test_recording_content_works_and_the_recorder_sees_its_statements(
    content_db: psycopg.Connection[Any],
) -> None:
    recording = RecordingConnection(content_db)
    content = recording_content(recording)
    assert recording.statements == []
    record = seed_memory(content, title="kit", text="one recorded write")
    assert record.id
    assert recording.statements, "the recorder saw nothing of the write"
    assert_no_old_tables(recording.statements)
