"""Copy contract on a disposable old-layout database.

The ordinary ``fresh_db`` fixture supplies the test endpoint and skips when
PostgreSQL is unavailable. Use ``-m 'not db'`` for an offline selection that
does not even probe PostgreSQL. A separate disposable clone avoids the
session fixture's keepalive connection during the exclusive copy.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from tests._cluster_roles import temporary_cluster_roles

pytestmark = pytest.mark.db


def _connect(address: str) -> psycopg.Connection[Any]:
    return psycopg.connect(
        make_conninfo(address, options="-c statement_timeout=120s -c lock_timeout=5s"),
        autocommit=True,
        connect_timeout=5,
    )


def _rows(
    address: str, query: str, params: tuple[Any, ...] = ()
) -> list[dict[str, Any]]:
    with _connect(address) as connection:
        with connection.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(query, params or None).fetchall()


def _snapshot(
    address: str, schemas: tuple[str, ...] = ("public",)
) -> dict[str, list[str]]:
    """Keep every old value, including derived/generated columns and ledger rows."""
    result: dict[str, list[str]] = {}
    with _connect(address) as connection:
        tables = connection.execute(
            "SELECT n.nspname, c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'p') "
            "ORDER BY n.nspname, c.relname",
            (list(schemas),),
        ).fetchall()
        for schema, table in tables:
            values = connection.execute(
                sql.SQL(
                    'SELECT to_jsonb(t)::text FROM {} AS t ORDER BY to_jsonb(t)::text COLLATE "C"'
                ).format(sql.Identifier(schema, table))
            ).fetchall()
            result[f"{schema}.{table}"] = [row[0] for row in values]
    return result


@pytest.fixture
def copy_database(request: pytest.FixtureRequest) -> Iterator[str]:
    # Resolve the fixture through the repository's guarded test endpoint.
    endpoint = str(request.getfixturevalue("fresh_db"))
    from precis.testing.db import PG_TEST_DSN, _drop_all_public_objects

    # The suite's session clone has a keepalive connection. Copying needs a
    # separate database with no such client, while retaining the template's
    # installed extensions so the test role need not install them itself.
    template = str(conninfo_to_dict(PG_TEST_DSN)["dbname"])
    database = f"precis_test_port_{uuid.uuid4().hex[:12]}"
    maintenance = make_conninfo(endpoint, dbname="postgres")
    address = make_conninfo(
        endpoint,
        dbname=database,
        connect_timeout=5,
        options="-c statement_timeout=120s -c lock_timeout=5s",
    )
    try:
        with _connect(maintenance) as connection:
            connection.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(database), sql.Identifier(template)
                )
            )
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip("copy tests need permission to clone the disposable test template")
    try:
        _drop_all_public_objects(address)
        yield address
    finally:
        with _connect(maintenance) as connection:
            connection.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                    sql.Identifier(database)
                )
            )


@pytest.fixture
def old_database(copy_database: str) -> Iterator[str]:
    address = copy_database
    from precis.store import Migrator

    migration_directory = Path(str(files("precis").joinpath("migrations")))
    Migrator(address, migration_directory).apply_all()
    with _connect(address) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO kinds (slug, title) VALUES "
            "('pcb', 'PCB'), ('se', 'SE'), ('cad', 'CAD'), ('design', 'Design') "
            "ON CONFLICT (slug) DO NOTHING"
        )
        connection.execute(
            "INSERT INTO actors (slug) VALUES ('fixture-author') ON CONFLICT DO NOTHING"
        )
        connection.execute(
            "INSERT INTO refs "
            "(ref_id, kind, title, set_by, meta, parent_id, retired_at, created_at, updated_at) VALUES "
            "(1100, 'paper', 'Paper', 'fixture-author', '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(1101, 'memory', 'Memory', NULL, '{\"filed_by\":\"memory-author\"}', NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z'), "
            "(1102, 'todo', 'Parent task', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(1103, 'todo', 'Child task', NULL, '{\"filed_by\":\"task-author\"}', 1102, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(1104, 'gripe', 'Gripe', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(1105, 'draft', 'Draft', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(1106, 'memory', 'Retired memory', NULL, '{}'::jsonb, NULL, '2026-02-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(1107, 'finding', 'Finding', NULL, '{\"claim\":\"A claim\"}', NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(900, 'job', 'Retired job', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(910, 'pcb', 'Board', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(911, 'se', 'Assembly', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(912, 'cad', 'Part design', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(913, 'design', 'Design', NULL, '{}'::jsonb, NULL, NULL, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO tags (namespace, value) VALUES ('STATUS', 'open') "
            "ON CONFLICT (namespace, value) DO NOTHING"
        )
        connection.execute(
            "INSERT INTO ref_tags (ref_id, tag_id, set_by) "
            "SELECT 1104, tag_id, 'fixture-author' FROM tags "
            "WHERE namespace = 'STATUS' AND value = 'open'"
        )
        connection.execute(
            "INSERT INTO chunks "
            "(chunk_id, ref_id, ord, chunk_kind, text, pos, parent_chunk_id, retired_at, set_by, meta, created_at) VALUES "
            "(1100, 1100, 0, 'paragraph', 'Collision paragraph', NULL, NULL, NULL, 'fixture-author', '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(200, 1100, 1, 'paragraph', 'Paper body', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(201, 1100, -1, 'card_combined', 'Paper card', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(202, 1101, 0, 'memory_body', 'Memory body', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(203, 1103, 0, 'todo_body', 'Task details', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(204, 1103, 1, 'todo_comment', 'Task comment', NULL, NULL, NULL, NULL, '{\"filed_by\":\"comment-author\"}', '2026-03-01T00:00:00Z'), "
            "(205, 1104, 0, 'gripe_body', 'Gripe details', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(206, 1104, 1, 'gripe_comment', 'Gripe comment', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-03-01T00:00:00Z'), "
            "(207, 1105, 0, 'heading', 'Section', 'Z', NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(208, 1105, 1, 'paragraph', 'Draft paragraph', 'a', 207, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(209, 1105, 2, 'paragraph', 'Retired paragraph', 'a', NULL, '2026-02-01T00:00:00Z', NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(210, 1105, 3, 'paragraph', 'Final paragraph', 'b', NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(211, 1100, 2, 'paragraph', 'Old paragraph', NULL, NULL, '2026-02-01T00:00:00Z', NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(212, 1100, 3, 'paragraph', 'Middle paragraph', NULL, NULL, '2026-02-02T00:00:00Z', NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(213, 1106, 0, 'memory_body', 'Retired body', NULL, NULL, '2026-02-01T00:00:00Z', NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(901, 900, 0, 'job_result', 'Old result', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(914, 910, 0, 'paragraph', 'Board piece', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(915, 911, 0, 'paragraph', 'Assembly trace', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(916, 911, 1, 'field', 'Assembly field', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z'), "
            "(917, 912, 0, 'paragraph', 'Part design piece', NULL, NULL, NULL, NULL, '{}'::jsonb, '2026-01-01T00:00:00Z')"
        )
        connection.execute(
            "UPDATE chunks SET block_ids = ARRAY[11, 12]::bigint[], "
            "section_path = ARRAY['Introduction'], page_first = 2, page_last = 3, "
            'token_count = 7, meta = \'{"custom":"kept"}\' WHERE chunk_id = 200'
        )
        connection.execute(
            "INSERT INTO chunk_supersede "
            "(old_chunk_id, new_chunk_id, src_ref_id, dst_ref_id, created_at) VALUES "
            "(211, 212, 1100, 1100, '2026-02-01T00:00:00Z'), (212, 200, 1100, 1100, '2026-02-02T00:00:00Z')"
        )
        connection.execute("SELECT setval('refs_ref_id_seq', 5000, true)")
        connection.execute("SELECT setval('chunks_chunk_id_seq', 6000, true)")
        # Backdated inserts activate the old body-revision trigger. Those
        # describe fixture construction, rather than a saved earlier edit.
        connection.execute("DELETE FROM revisions")
        connection.execute("DELETE FROM chunk_events")
        connection.execute("DELETE FROM ref_events")
    # The runner is the only connected client during all normal checks/runs.
    yield address


def _run(address: str) -> None:
    from precis.port.runner import Runner

    Runner().run(address)


def test_check_accepts_the_old_layout_without_changing_any_rows_or_creating_schemas(
    old_database: str,
) -> None:
    from precis.port.runner import Runner

    before = _snapshot(old_database, ("public", "core", "port"))
    Runner().check(old_database)
    assert _snapshot(old_database, ("public", "core", "port")) == before
    assert (
        _rows(old_database, "SELECT to_regnamespace('port') AS value")[0]["value"]
        is None
    )
    assert (
        _rows(old_database, "SELECT to_regnamespace('core') AS value")[0]["value"]
        is None
    )


def test_check_refuses_an_old_schema_that_is_missing_the_last_migration(
    old_database: str,
) -> None:
    from precis.port.runner import PortError, Runner

    with _connect(old_database) as connection:
        connection.execute(
            "DELETE FROM _migrations WHERE plugin = 'precis' "
            "AND version = (SELECT max(version) FROM _migrations WHERE plugin = 'precis')"
        )
    with pytest.raises(PortError, match=r"(?i)(migration|9\.0\.1)") as refused:
        Runner().check(old_database)
    assert any(
        word in str(refused.value).lower()
        for word in ("migrate", "upgrade", "restore", "install")
    )


def test_check_refuses_a_schema_newer_than_the_supported_old_release(
    old_database: str,
) -> None:
    from precis.port.runner import PortError, Runner

    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO _migrations (plugin, version, checksum) VALUES ('precis', '9999_future', 'test')"
        )
    with pytest.raises(PortError, match=r"(?i)(migration|9\.0\.1|schema)"):
        Runner().check(old_database)


def test_check_refuses_a_role_that_does_not_own_the_old_tables(
    old_database: str,
) -> None:
    from precis.port.runner import PortError, Runner

    with temporary_cluster_roles(old_database, ("port_other_owner",)):
        try:
            with _connect(old_database) as connection:
                connection.execute("ALTER TABLE _migrations OWNER TO port_other_owner")
            with pytest.raises(
                PortError, match=r"Connect as port_other_owner"
            ) as refused:
                Runner().check(old_database)
            assert "owns the old tables" in str(refused.value)
        finally:
            with _connect(old_database) as connection:
                connection.execute("ALTER TABLE _migrations OWNER TO CURRENT_USER")


def test_check_refuses_another_connected_session_even_when_it_is_idle(
    old_database: str,
) -> None:
    from precis.port.runner import PortError, Runner

    with _connect(old_database):
        with pytest.raises(
            PortError, match=r"(?i)(session|connection|client)"
        ) as refused:
            Runner().check(old_database)
        assert any(
            word in str(refused.value).lower()
            for word in ("stop", "close", "disconnect")
        )


def test_check_names_the_connected_role_and_accepts_it_only_when_it_is_ignored(
    old_database: str,
) -> None:
    from precis.port.runner import PortError, Runner

    with _connect(old_database) as other:
        row = other.execute("SELECT current_user").fetchone()
        assert row is not None
        role = str(row[0])
        with pytest.raises(PortError, match=r"--ignore-role") as refused:
            Runner(ignore_roles=["some-other-role"]).check(old_database)
        assert f"connected roles: {role}" in str(refused.value)
        Runner(ignore_roles=[role]).check(old_database)


def test_check_refuses_records_in_an_unstarted_destination(old_database: str) -> None:
    from mcp_dispatch_pg.migrate import Runner as CoreRunner

    from precis.port.runner import PortError, Runner

    CoreRunner().migrate(old_database)
    with _connect(old_database) as connection:
        connection.execute("INSERT INTO core.actor (slug) VALUES ('test')")
        connection.execute(
            "INSERT INTO core.type (slug, code, module) VALUES ('test', 'zz', 'test')"
        )
        connection.execute(
            "INSERT INTO core.record (type, text, hash, created_by) "
            "VALUES ('test', 'Existing', core._record_hash('test', NULL, 'Existing', NULL, NULL), 'test')"
        )
    with pytest.raises(
        PortError, match=r"(?i)(empty|record).*(restore|fresh|empty|remove|clear)"
    ):
        Runner().check(old_database)


def test_check_refuses_an_insufficient_pgvector_version(
    old_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import precis.port.runner as runner

    minimum = runner.MIN_VECTOR_VERSION
    monkeypatch.setattr(
        runner,
        "MIN_VECTOR_VERSION",
        (999, 0, 0) if isinstance(minimum, tuple) else "999.0.0",
    )
    with pytest.raises(runner.PortError, match=r"(?i)vector") as refused:
        runner.Runner().check(old_database)
    assert any(
        word in str(refused.value).lower() for word in ("upgrade", "install", "update")
    )


def test_check_refuses_a_missing_vector_extension(old_database: str) -> None:
    from precis.port.runner import PortError, Runner

    # This database is the private disposable clone, never the maintained
    # template. Dropping the extension can also drop its dependent tables.
    try:
        with _connect(old_database) as connection:
            connection.execute("DROP EXTENSION vector CASCADE")
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip("testing a missing extension requires its owning role")
    with pytest.raises(PortError, match=r"(?i)vector") as refused:
        Runner().check(old_database)
    assert "install" in str(refused.value).lower()


def test_check_refuses_vector_installed_outside_public(old_database: str) -> None:
    from precis.port.runner import PortError, Runner

    try:
        with _connect(old_database) as connection:
            connection.execute("CREATE SCHEMA misplaced_vector")
            connection.execute("ALTER EXTENSION vector SET SCHEMA misplaced_vector")
    except psycopg.errors.InsufficientPrivilege:
        pytest.skip("testing the extension schema requires its owning role")
    with pytest.raises(PortError, match=r"(?i)vector") as refused:
        Runner().check(old_database)
    assert "public" in str(refused.value)


def test_a_paper_keeps_its_id_and_its_body_pieces(old_database: str) -> None:
    _run(old_database)
    assert _rows(
        old_database, "SELECT id, type, title, root FROM core.record WHERE id = 1100"
    ) == [{"id": 1100, "type": "paper", "title": "Paper", "root": None}]
    assert _rows(
        old_database, "SELECT id, root, text, pos FROM core.record WHERE id = 200"
    ) == [{"id": 200, "root": 1100, "text": "Paper body", "pos": 1.0}]


def test_a_memory_body_becomes_the_text_of_its_thing(old_database: str) -> None:
    _run(old_database)
    assert _rows(
        old_database, "SELECT title, text, root FROM core.record WHERE id = 1101"
    ) == [{"title": "Memory", "text": "Memory body", "root": None}]
    assert _rows(old_database, "SELECT new_id FROM port.piece WHERE old_id = 202") == [
        {"new_id": 1101}
    ]
    assert not _rows(old_database, "SELECT id FROM core.record WHERE root = 1101")


def test_non_object_metadata_is_left_out_and_reported(
    old_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from precis.port.runner import Runner

    values = [(1102, 'broken {"json"'), (1103, ["old", {"pipeline": "content"}])]
    with _connect(old_database) as connection:
        for ref_id, meta in values:
            connection.execute(
                "UPDATE refs SET meta = %s WHERE ref_id = %s", (Jsonb(meta), ref_id)
            )
    before = _snapshot(old_database)
    runner = Runner()
    for step in (1, 2):
        runner.run(old_database, step=step)
    assert (
        _rows(
            old_database,
            "SELECT id FROM core.record WHERE id IN (1102, 1103) ORDER BY id",
        )
        == []
    )
    assert _rows(
        old_database,
        "SELECT ref_id, reason FROM port.left_out WHERE reason = 'metadata' ORDER BY ref_id",
    ) == [{"ref_id": ref_id, "reason": "metadata"} for ref_id, _ in values]
    assert "02 left out things metadata todo: 2" in capsys.readouterr().out
    assert _snapshot(old_database) == before


def test_a_finding_keeps_its_claim_fields_on_one_thing(old_database: str) -> None:
    _run(old_database)
    assert _rows(
        old_database, "SELECT title, data FROM core.record WHERE id = 1107"
    ) == [{"title": "Finding", "data": {"claim": "A claim"}}]
    assert not _rows(old_database, "SELECT id FROM core.record WHERE root = 1107")


def test_a_todo_keeps_its_parent_and_comment_without_moving_the_edit_clock_to_the_comment(
    old_database: str,
) -> None:
    _run(old_database)
    task = _rows(
        old_database,
        "SELECT root, parent, text, edited_at FROM core.record WHERE id = 1103",
    )[0]
    assert task["root"] is None
    assert task["parent"] == 1102
    assert task["text"] == "Task details"
    assert task["edited_at"] is None or task["edited_at"].isoformat().startswith(
        "2026-01-01"
    )
    assert _rows(old_database, "SELECT root, text FROM core.record WHERE id = 204") == [
        {"root": 1103, "text": "Task comment"}
    ]


def test_a_gripe_keeps_its_body_and_comment(old_database: str) -> None:
    _run(old_database)
    assert _rows(old_database, "SELECT text FROM core.record WHERE id = 1104") == [
        {"text": "Gripe details"}
    ]
    assert _rows(old_database, "SELECT root, text FROM core.record WHERE id = 206") == [
        {"root": 1104, "text": "Gripe comment"}
    ]


def test_draft_positions_keep_byte_order_without_retired_siblings(
    old_database: str,
) -> None:
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT id, pos FROM core.record WHERE root = 1105 AND parent IS NULL ORDER BY pos",
    ) == [
        {"id": 207, "pos": 1.0},
        {"id": 210, "pos": 2.0},
    ]
    assert _rows(
        old_database, "SELECT parent, pos FROM core.record WHERE id = 208"
    ) == [{"parent": 207, "pos": 1.0}]


def test_retired_content_stays_only_in_the_old_tables(old_database: str) -> None:
    _run(old_database)
    assert not _rows(
        old_database, "SELECT id FROM core.record WHERE id IN (1106, 213, 209)"
    )
    assert not _rows(
        old_database, "SELECT id FROM core.record WHERE retired_at IS NOT NULL"
    )
    assert _rows(
        old_database,
        "SELECT ref_id FROM refs WHERE ref_id = 1106 AND retired_at IS NOT NULL",
    )
    assert _rows(
        old_database, "SELECT reason FROM port.piece_left_out WHERE old_id = 209"
    ) == [{"reason": "retired"}]


def test_superseded_pieces_alias_the_terminal_without_copying_old_text(
    old_database: str,
) -> None:
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT old_id, new_id, destination FROM port.piece WHERE old_id IN (211, 212) ORDER BY old_id",
    ) == [
        {"old_id": 211, "new_id": 200, "destination": "alias"},
        {"old_id": 212, "new_id": 200, "destination": "alias"},
    ]
    assert not _rows(
        old_database, "SELECT id FROM core.record WHERE id IN (211, 212) OR version"
    )


def test_saved_ref_content_stays_in_the_source_and_supplies_the_current_edit_clock(
    old_database: str,
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO revisions (target_kind, target_id, at, event, actor, reason, prev_state) "
            "SELECT 'ref', ref_id, '2026-02-03T00:00:00Z', 'edited', 'memory-editor', 'Rewrite', "
            "to_jsonb(r) || jsonb_build_object('title', 'Earlier memory', "
            "'updated_at', '2026-01-01T00:00:00Z', 'chunks', "
            "jsonb_build_array(jsonb_build_object('chunk_id', 202, 'ord', 0, "
            "'chunk_kind', 'memory_body', 'text', 'Earlier body'))) "
            "FROM refs r WHERE ref_id = 1101"
        )
    before = _snapshot(old_database)
    _run(old_database)
    assert not _rows(
        old_database,
        "SELECT id FROM core.record WHERE version OR title = 'Earlier memory' OR text = 'Earlier body'",
    )
    assert _snapshot(old_database) == before
    assert _rows(
        old_database,
        "SELECT title, text, edited_by, edited_at = '2026-02-03T00:00:00Z' AS same_time "
        "FROM core.record WHERE id = 1101",
    ) == [
        {
            "title": "Memory",
            "text": "Memory body",
            "edited_by": "memory-editor",
            "same_time": True,
        }
    ]


def test_saved_draft_text_stays_in_the_source_and_supplies_the_current_edit_clock(
    old_database: str,
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO chunk_events (chunk_id, ts, event_kind, prev_text, source) "
            "VALUES (208, '2026-02-03T00:00:00Z', 'edited', 'Earlier draft text', "
            '\'{"writer":{"actor":"draft-editor"}}\')'
        )
    before = _snapshot(old_database)
    _run(old_database)
    assert not _rows(
        old_database,
        "SELECT id FROM core.record WHERE version OR text = 'Earlier draft text'",
    )
    assert _snapshot(old_database) == before
    assert _rows(
        old_database,
        "SELECT text, edited_by, edited_at = '2026-02-03T00:00:00Z' AS same_time "
        "FROM core.record WHERE id = 208",
    ) == [{"text": "Draft paragraph", "edited_by": "draft-editor", "same_time": True}]


def test_a_draft_event_registers_its_writer_actor_and_preserves_the_editor(
    old_database: str,
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO chunk_events (chunk_id, ts, event_kind, prev_text, source) "
            "VALUES (208, '2026-02-03T00:00:00Z', 'edited', 'Before the edit', "
            '\'{"writer":{"actor":"draft-editor"}}\')'
        )
    _run(old_database)
    assert _rows(old_database, "SELECT edited_by FROM core.record WHERE id = 208") == [
        {"edited_by": "draft-editor"}
    ]
    assert _rows(
        old_database, "SELECT slug FROM core.actor WHERE slug = 'draft-editor'"
    ) == [{"slug": "draft-editor"}]


def test_old_logs_and_saved_bodies_remain_only_in_the_source(old_database: str) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO ref_events(ref_id, source, event, ts) VALUES "
            "(1100, 'clock-editor', 'title_changed', '2026-03-01T00:00:00Z'), "
            "(1102, 'title-editor', 'title_changed', '2026-03-01T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO chunk_events(chunk_id, event_kind, prev_text, source, ts) VALUES "
            "(208, 'edited', 'Saved draft', '{\"actor\":\"clock-editor\"}', '2026-03-02T00:00:00Z'), "
            "(200, 'created', NULL, '{\"actor\":\"piece-creator\"}', '2026-01-01T00:00:00Z'), "
            "(202, 'edited', 'Saved memory', '{\"actor\":\"body-editor\"}', '2026-03-04T00:00:00Z')"
        )
        connection.execute(
            "INSERT INTO revisions(target_kind, target_id, event, actor, reason, prev_state, at) "
            "SELECT 'ref', ref_id, 'edited', 'revision-editor', 'Saved body', "
            "to_jsonb(r) || jsonb_build_object('title', 'Saved title', 'pdf_sha256', repeat('f', 64), 'chunks', "
            "jsonb_build_array(jsonb_build_object('chunk_id', 300, 'ord', 0, "
            "'chunk_kind', 'paragraph', 'text', 'Saved paper body'))), '2026-03-03T00:00:00Z' "
            "FROM refs r WHERE ref_id = 1100"
        )
        connection.execute(
            "INSERT INTO chunk_corrections(ref_id, chunk_id, extracted_span, corrected_span, tier, created_by) "
            "VALUES (1100, 200, 'bad span', 'correct span', 'human-read', 'correction-reader')"
        )
    before = _snapshot(old_database)
    for table in (
        "ref_events",
        "chunk_events",
        "revisions",
        "chunk_corrections",
        "chunk_supersede",
    ):
        assert before[f"public.{table}"]
    _run(old_database)
    assert _snapshot(old_database) == before
    assert not _rows(old_database, "SELECT id FROM core.record WHERE version")
    assert not _rows(
        old_database, "SELECT id FROM core.event WHERE event LIKE 'legacy.%'"
    )
    assert not _rows(old_database, "SELECT id FROM port.new_event")
    assert not _rows(
        old_database,
        "SELECT id FROM core.record WHERE text IN ('Saved draft', 'Saved memory', 'Saved paper body') "
        "OR title = 'Saved title'",
    )
    assert not _rows(old_database, "SELECT old_id FROM port.piece WHERE old_id = 300")
    assert _rows(
        old_database,
        "SELECT id, edited_by, edited_at = expected.at AS same_time FROM core.record "
        "JOIN (VALUES (1100, '2026-03-03T00:00:00Z'::timestamptz), "
        "(1101, '2026-03-04T00:00:00Z'::timestamptz), "
        "(1102, '2026-03-01T00:00:00Z'::timestamptz), "
        "(208, '2026-03-02T00:00:00Z'::timestamptz)) expected(id, at) USING(id) ORDER BY id",
    ) == [
        {"id": 208, "edited_by": "clock-editor", "same_time": True},
        {"id": 1100, "edited_by": "revision-editor", "same_time": True},
        {"id": 1101, "edited_by": "body-editor", "same_time": True},
        {"id": 1102, "edited_by": "title-editor", "same_time": True},
    ]
    assert _rows(old_database, "SELECT created_by FROM core.record WHERE id = 200") == [
        {"created_by": "piece-creator"}
    ]
    assert _rows(old_database, "SELECT blob FROM core.record WHERE id = 1100") == [
        {"blob": None}
    ]


def test_orphan_ref_history_is_archived_without_needing_a_destination_record(
    old_database: str,
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO revisions(target_kind, target_id, event, actor, reason, prev_state) "
            "VALUES ('ref', 4999, 'edited', 'fixture-author', 'Deleted thing', "
            '\'{"kind":"memory","title":"Deleted memory"}\')'
        )
    before = _snapshot(old_database)
    _run(old_database)
    assert _snapshot(old_database) == before
    assert not _rows(
        old_database, "SELECT id FROM core.record WHERE id = 4999 OR version"
    )


@pytest.mark.parametrize("source_piece", [False, True])
def test_superseded_piece_names_alias_but_links_and_tags_stay_only_in_source(
    old_database: str, capsys: pytest.CaptureFixture[str], source_piece: bool
) -> None:
    with _connect(old_database) as connection:
        connection.execute("INSERT INTO relations(slug) VALUES ('port-edge')")
        for link_id, piece in enumerate((211, 212, 200), start=1600):
            connection.execute(
                "INSERT INTO links(link_id, src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation, set_by, meta) "
                "VALUES (%s, %s, %s, %s, %s, 'port-edge', 'fixture-author', jsonb_build_object('old_piece', %s::bigint))",
                (
                    link_id,
                    1100 if source_piece else 1101,
                    piece if source_piece else None,
                    1101 if source_piece else 1100,
                    None if source_piece else piece,
                    piece,
                ),
            )
        connection.execute(
            "INSERT INTO tags(namespace, value) VALUES ('OPEN', 'survivor-proof')"
        )
        connection.execute(
            "INSERT INTO chunk_tags(chunk_id, tag_id, set_by) SELECT c.chunk_id, t.tag_id, 'fixture-author' "
            "FROM chunks c CROSS JOIN tags t WHERE c.chunk_id IN (211, 212, 200) "
            "AND t.namespace = 'OPEN' AND t.value = 'survivor-proof'"
        )
        connection.execute("UPDATE chunks SET handle = 'pc200' WHERE chunk_id = 211")
    _run(old_database)
    assert _rows(
        old_database, "SELECT src, dst, note FROM core.link WHERE type = 'port-edge'"
    ) == [
        {
            "src": 200 if source_piece else 1101,
            "dst": 1101 if source_piece else 200,
            "note": {"old_piece": 200},
        }
    ]
    assert _rows(
        old_database,
        "SELECT new_id FROM port.link WHERE old_id IN (1600, 1601, 1602) ORDER BY old_id",
    ) == [{"new_id": None}, {"new_id": None}, {"new_id": 1602}]
    assert _rows(
        old_database,
        "SELECT t.record FROM core.tagging t JOIN core.alias a ON a.record = t.tag "
        "WHERE a.scheme = 'tag' AND a.value = 'survivor-proof'",
    ) == [{"record": 200}]
    assert _rows(
        old_database,
        "SELECT value, record FROM core.alias WHERE scheme = 'handle' "
        "AND value IN ('pc200', 'pc211', 'pc212') ORDER BY value",
    ) == [{"value": f"pc{piece}", "record": 200} for piece in (200, 211, 212)]
    output = capsys.readouterr().out
    assert "left out links retired links: 2" in output
    assert "left out taggings retired piece: 2" in output
    assert "duplicate names handle:" in output


@pytest.mark.parametrize("terminal", [1100, 901, 300])
def test_piece_chains_use_the_terminal_map_or_skip_an_uncopied_terminal(
    old_database: str, terminal: int
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE chunk_supersede SET new_chunk_id = %s WHERE old_chunk_id = 212",
            (terminal,),
        )
    _run(old_database)
    target = _rows(old_database, "SELECT new_id FROM port.piece WHERE old_id = 1100")[
        0
    ]["new_id"]
    assert target > 6000
    expected = target if terminal == 1100 else None
    assert _rows(
        old_database,
        "SELECT old_id, new_id, destination FROM port.piece WHERE old_id IN (211, 212) ORDER BY old_id",
    ) == [
        {
            "old_id": piece,
            "new_id": expected,
            "destination": "alias" if expected else "skipped",
        }
        for piece in (211, 212)
    ]
    assert not _rows(
        old_database, "SELECT id FROM core.record WHERE id IN (211, 212) OR version"
    )


def test_a_piece_successor_cycle_still_refuses_the_copy(old_database: str) -> None:
    from precis.port.runner import PortError

    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE chunk_supersede SET new_chunk_id = 211 WHERE old_chunk_id = 212"
        )
    with pytest.raises(PortError, match="(old_piece_once|redirects)"):
        _run(old_database)


@pytest.mark.parametrize(
    "root, kind",
    [
        (1101, "memory_body"),
        (1103, "todo_body"),
        (1104, "gripe_body"),
        (1107, "finding_body"),
    ],
)
def test_old_body_pieces_alias_the_thing_without_replacing_its_current_body(
    old_database: str, root: int, kind: str
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO chunks(chunk_id, ref_id, ord, chunk_kind, text, retired_at, created_at) "
            "VALUES (250, %s, 10, %s, 'Old body', '2026-02-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (root, kind),
        )
    _run(old_database)
    assert _rows(
        old_database, "SELECT new_id, destination FROM port.piece WHERE old_id = 250"
    ) == [{"new_id": root, "destination": "alias"}]
    assert not _rows(
        old_database, "SELECT id FROM core.record WHERE version OR text = 'Old body'"
    )


@pytest.mark.parametrize("include_survivor", [False, True])
def test_aliased_piece_derivations_are_counted_as_retired_and_never_win_a_slot(
    old_database: str, capsys: pytest.CaptureFixture[str], include_survivor: bool
) -> None:
    pieces = [211, 212, 200] if include_survivor else [211, 212]
    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE chunks SET keywords = ARRAY[text] WHERE chunk_id = ANY(%s)",
            (pieces,),
        )
        connection.execute(
            "INSERT INTO chunk_summaries(chunk_id, summarizer, text) "
            "SELECT chunk_id, 'rake-lemma', text FROM chunks WHERE chunk_id = ANY(%s)",
            (pieces,),
        )
        connection.execute(
            "INSERT INTO chunk_embeddings(chunk_id, embedder, vector, status, ref_id, kind) "
            "SELECT chunk_id, 'bge-m3', array_fill(0.1::real, ARRAY[1024])::public.vector, 'ok', ref_id, 'paper' "
            "FROM chunks WHERE chunk_id = ANY(%s)",
            (pieces,),
        )
    _run(old_database)
    assert _rows(old_database, "SELECT text FROM core.summary WHERE record = 200") == (
        [{"text": "Paper body"}] if include_survivor else []
    )
    assert _rows(old_database, "SELECT terms FROM core.keyword WHERE record = 200") == (
        [{"terms": ["Paper body"]}] if include_survivor else []
    )
    assert _rows(
        old_database, "SELECT record FROM core.embedding WHERE record = 200"
    ) == ([{"record": 200}] if include_survivor else [])
    output = capsys.readouterr().out
    assert "omitted summaries chunk_summaries retired: 2" in output
    assert "omitted keywords retired: 2" in output
    assert "omitted vectors chunk_embeddings retired: 2" in output


def test_an_aliased_card_is_counted_as_a_retired_summary_source(
    old_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE chunks SET chunk_kind = 'card_combined', ord = -2 WHERE chunk_id = 211"
        )
    _run(old_database)
    assert not _rows(
        old_database,
        "SELECT record FROM core.summary WHERE record = 200 AND kind = 'card_combined'",
    )
    assert "omitted summaries card retired: 1" in capsys.readouterr().out


def test_an_omitted_old_job_and_its_result_stay_readable_through_the_store(
    old_database: str,
) -> None:
    from precis.store import Store

    before = _snapshot(old_database)
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT id, type FROM core.record WHERE id IN (1100, 1101) ORDER BY id",
    ) == [{"id": 1100, "type": "paper"}, {"id": 1101, "type": "memory"}]
    assert not _rows(old_database, "SELECT id FROM core.record WHERE id IN (900, 901)")

    store = Store.connect(old_database, min_size=1, max_size=2)
    try:
        job = store.get_ref(kind="job", id=900)
        results = store.chunks.list_chunks_for_ref(900)
    finally:
        store.close()

    assert job is not None
    assert (job.id, job.kind, job.title) == (900, "job", "Retired job")
    assert [(c.id, c.chunk_kind, c.text) for c in results] == [
        (901, "job_result", "Old result")
    ]
    assert _snapshot(old_database) == before


def test_jobs_are_omitted_and_reported(
    old_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(old_database)
    assert not _rows(old_database, "SELECT id FROM core.record WHERE id IN (900, 901)")
    assert _rows(
        old_database, "SELECT old_id, new_id FROM port.piece WHERE old_id = 901"
    ) == [{"old_id": 901, "new_id": None}]
    output = capsys.readouterr().out.lower()
    assert "left out things job job: 1" in output
    assert "left out pieces job job: 1" in output


@pytest.mark.parametrize(
    "reason, kind",
    [
        ("job", "job"),
        ("agentlog", "agentlog"),
        ("retired", "paper"),
        ("metadata", "todo"),
    ],
)
def test_each_thing_cut_excludes_all_dependents_with_its_reason(
    old_database: str, capsys: pytest.CaptureFixture[str], reason: str, kind: str
) -> None:
    from precis.port.runner import Runner

    with _connect(old_database) as connection, connection.transaction():
        connection.execute(
            "INSERT INTO kinds(slug, title) VALUES (%s, 'Cut fixture') ON CONFLICT DO NOTHING",
            (kind,),
        )
        connection.execute(
            "INSERT INTO refs(ref_id, kind, title, handle, code, meta, retired_at) "
            "VALUES (1500, %s, 'Left behind', 'left-behind', 'left-code', %s, "
            "CASE WHEN %s = 'retired' THEN '2026-02-01T00:00:00Z'::timestamptz END)",
            (
                kind,
                Jsonb(
                    "broken"
                    if reason == "metadata"
                    else {"pipeline": {"pending": True}}
                ),
                reason,
            ),
        )
        connection.execute(
            "INSERT INTO chunks(chunk_id, ref_id, ord, chunk_kind, text, handle, keywords, meta, accesses) "
            "VALUES (1501, 1500, 0, 'paragraph', 'Left piece', 'left-piece', ARRAY['left'], '{\"no_index\":true}', 7)"
        )
        # A successor on another live thing must not rescue an excluded owner's piece.
        connection.execute(
            "INSERT INTO chunk_supersede(old_chunk_id, new_chunk_id, src_ref_id, dst_ref_id) VALUES (1501, 200, 1500, 1100)"
        )
        connection.execute(
            "INSERT INTO ref_identifiers(id_kind, id_value, ref_id) VALUES ('cut-id', 'left-id', 1500)"
        )
        connection.execute(
            "INSERT INTO identifier_schemes(scheme) VALUES ('cut-alias')"
        )
        connection.execute(
            "INSERT INTO ref_aliases(scheme, value, ref_id) VALUES ('cut-alias', 'left-alias', 1500)"
        )
        connection.execute(
            "INSERT INTO tags(tag_id, namespace, value) VALUES (1502, 'OPEN', 'cut:owner')"
        )
        connection.execute(
            "INSERT INTO ref_tags(ref_id, tag_id, set_by) VALUES (1500, 1502, 'fixture-author')"
        )
        connection.execute(
            "INSERT INTO chunk_tags(chunk_id, tag_id, set_by) VALUES (1501, 1502, 'fixture-author')"
        )
        connection.execute("INSERT INTO relations(slug) VALUES ('cut-edge')")
        connection.execute(
            "INSERT INTO links(link_id, src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, relation, set_by) VALUES "
            "(1503, 1100, NULL, 1500, NULL, 'cut-edge', 'fixture-author'), (1504, 1100, NULL, 1500, 1501, 'cut-edge', 'fixture-author'), "
            "(1505, 1500, NULL, 1100, NULL, 'cut-edge', 'fixture-author'), (1506, 1500, 1501, 1100, NULL, 'cut-edge', 'fixture-author')"
        )
        connection.execute(
            "INSERT INTO chunk_embeddings(chunk_id, embedder, vector, ref_id, kind) "
            "VALUES (1501, 'bge-m3', array_fill(0.125::real, ARRAY[1024])::public.vector, 1500, %s)",
            (kind,),
        )
        connection.execute(
            "INSERT INTO ref_embeddings(ref_id, embedder, embedding) VALUES (1500, 'bge-m3', array_fill(0.125::real, ARRAY[1024])::public.vector)"
        )
        connection.execute(
            "INSERT INTO chunk_summaries(chunk_id, summarizer, text) VALUES (1501, 'rake-lemma', 'Left summary')"
        )
        connection.execute(
            "INSERT INTO chunk_blobs(chunk_id, bytes, mime, sha256, size_bytes) "
            "VALUES (1501, convert_to('left bytes', 'UTF8'), 'image/png', encode(sha256(convert_to('left bytes', 'UTF8')), 'hex'), 10)"
        )
        connection.execute(
            "INSERT INTO ref_reads(ref_id, n_agent, n_human) VALUES (1500, 2, 3)"
        )
        connection.execute(
            "INSERT INTO ref_body_bytes(ref_id, body_bytes, computed_at) VALUES (1500, 10, '2026-02-01T00:00:00Z') ON CONFLICT (ref_id) DO UPDATE SET body_bytes = EXCLUDED.body_bytes"
        )
    before = _snapshot(old_database)
    Runner().check(old_database)
    count = 2 if reason == "job" else 1
    assert (
        f"planned left out things {reason} {kind}: {count}" in capsys.readouterr().out
    )
    _run(old_database)
    assert _snapshot(old_database) == before
    assert not _rows(
        old_database,
        "SELECT id FROM core.record WHERE id IN (1500,1501) OR retired_at IS NOT NULL",
    )
    assert _rows(old_database, "SELECT new_id FROM port.piece WHERE old_id = 1501") == [
        {"new_id": None}
    ]
    assert not _rows(
        old_database,
        "SELECT value FROM core.alias WHERE value IN ('left-behind','left-code','left-piece','left-id','left-alias','pc1501')",
    )
    assert not _rows(old_database, "SELECT id FROM core.link WHERE type = 'cut-edge'")
    assert not _rows(
        old_database, "SELECT record FROM core.tagging WHERE record IN (1500,1501)"
    )
    assert not _rows(
        old_database, "SELECT record FROM core.summary WHERE text = 'Left summary'"
    )
    assert not _rows(
        old_database, "SELECT record FROM core.keyword WHERE terms @> ARRAY['left']"
    )
    assert not _rows(
        old_database,
        "SELECT hash FROM core.blob WHERE bytes = convert_to('left bytes','UTF8')",
    )
    assert not _rows(
        old_database, "SELECT record FROM core.state WHERE record IN (1500,1501)"
    )
    assert not _rows(
        old_database, "SELECT record FROM core.attention WHERE record IN (1500,1501)"
    )
    assert (
        _rows(
            old_database,
            "SELECT reason FROM port.embedding_source WHERE old_id IN (1500,1501) ORDER BY source",
        )
        == [{"reason": reason}] * 2
    )
    output = capsys.readouterr().out
    piece_count = 3 if reason == "retired" else count
    for label in (
        f"02 left out things {reason} {kind}: {count}",
        f"03 left out pieces {reason} {kind}: {piece_count}",
        f"04 left out links {reason} links: 4",
        f"05 left out names {reason} thing_handle: 1",
        f"06 left out taggings {reason} thing: 1",
        f"06 left out taggings {reason} piece: 1",
        f"07 left out blobs {reason} chunk_blobs: 1",
        f"08 omitted summaries chunk_summaries {reason}: 1",
        f"08 omitted keywords {reason}: 1",
        f"09 left out read ledgers {reason} ref_reads: 1",
    ):
        assert label in output
    Runner().status(old_database)
    assert f"04 left out links {reason} links: 4" in capsys.readouterr().out


def test_an_exported_design_keeps_its_record_and_of_its_pieces_only_fields(
    old_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT id, type, root FROM core.record WHERE id IN (910, 911, 914, 915, 916) ORDER BY id",
    ) == [
        {"id": 910, "type": "pcb", "root": None},
        {"id": 911, "type": "se", "root": None},
        {"id": 916, "type": "field", "root": 911},
    ]
    assert _rows(
        old_database,
        "SELECT old_id, new_id FROM port.piece WHERE old_id IN (914, 915, 916) ORDER BY old_id",
    ) == [
        {"old_id": 914, "new_id": None},
        {"old_id": 915, "new_id": None},
        {"old_id": 916, "new_id": 916},
    ]
    output = capsys.readouterr().out.lower()
    assert "left out pieces exported_design pcb: 1" in output
    assert "left out pieces exported_design se: 1" in output


def test_a_design_kind_that_stays_keeps_its_record_and_every_piece(
    old_database: str,
) -> None:
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT id, root FROM core.record WHERE id IN (912, 913, 917) ORDER BY id",
    ) == [
        {"id": 912, "root": None},
        {"id": 913, "root": None},
        {"id": 917, "root": 912},
    ]


def test_only_colliding_piece_ids_are_reminted_above_both_old_sequences(
    old_database: str,
) -> None:
    _run(old_database)
    remapped = _rows(old_database, "SELECT new_id FROM port.piece WHERE old_id = 1100")[
        0
    ]["new_id"]
    assert remapped > 6000
    assert _rows(
        old_database, "SELECT root, text FROM core.record WHERE id = %s", (remapped,)
    ) == [{"root": 1100, "text": "Collision paragraph"}]
    assert _rows(old_database, "SELECT new_id FROM port.piece WHERE old_id = 200") == [
        {"new_id": 200}
    ]
    assert (
        _rows(old_database, "SELECT nextval('core.record_id_seq') AS value")[0]["value"]
        > remapped
    )


def test_authors_come_from_set_by_and_recorded_filed_by(old_database: str) -> None:
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT id, created_by FROM core.record WHERE id IN (1100, 1101, 204) ORDER BY id",
    ) == [
        {"id": 204, "created_by": "comment-author"},
        {"id": 1100, "created_by": "fixture-author"},
        {"id": 1101, "created_by": "memory-author"},
    ]
    actors = {row["slug"] for row in _rows(old_database, "SELECT slug FROM core.actor")}
    assert {
        "fixture-author",
        "memory-author",
        "task-author",
        "comment-author",
    } <= actors
    assert (
        _rows(old_database, "SELECT created_by FROM core.record WHERE id = 1102")[0][
            "created_by"
        ]
        in actors
    )


def test_a_structured_filing_origin_supplies_the_author_of_a_thing_and_comment(
    old_database: str,
) -> None:
    origin = '{"filed_by":{"actor":"nested-author","principal":"user:fixture","model":"model-x"}}'
    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE refs SET meta = %s::jsonb WHERE ref_id = 1101", (origin,)
        )
        connection.execute(
            "UPDATE chunks SET meta = %s::jsonb WHERE chunk_id = 204", (origin,)
        )
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT id, created_by FROM core.record WHERE id IN (1101, 204) ORDER BY id",
    ) == [
        {"id": 204, "created_by": "nested-author"},
        {"id": 1101, "created_by": "nested-author"},
    ]
    assert _rows(
        old_database, "SELECT slug FROM core.actor WHERE slug = 'nested-author'"
    ) == [{"slug": "nested-author"}]
    assert not _rows(old_database, "SELECT slug FROM core.actor WHERE slug LIKE '{%'")


def test_piece_locators_and_fields_stay_in_data_and_tokens_are_preserved(
    old_database: str,
) -> None:
    _run(old_database)
    row = _rows(old_database, "SELECT data, tokens FROM core.record WHERE id = 200")[0]
    assert row["tokens"] == 7
    assert row["data"]["custom"] == "kept"
    assert row["data"]["block_ids"] == [11, 12]
    assert row["data"]["section_path"] == ["Introduction"]
    assert row["data"]["page_first"] == 2
    assert row["data"]["page_last"] == 3


def test_cards_are_deferred_to_summaries_and_are_mapped_to_their_thing(
    old_database: str,
) -> None:
    _run(old_database)
    assert _rows(old_database, "SELECT new_id FROM port.piece WHERE old_id = 201") == [
        {"new_id": 1100}
    ]
    assert not _rows(
        old_database, "SELECT id FROM core.record WHERE text = 'Paper card'"
    )
    assert _rows(
        old_database,
        "SELECT record FROM core.summary WHERE record = 1100 AND kind = 'card_combined'",
    ) == [{"record": 1100}]


def test_every_piece_is_mapped_once_and_every_record_has_valid_references_and_hash(
    old_database: str,
) -> None:
    _run(old_database)
    assert not _rows(
        old_database,
        "SELECT c.chunk_id FROM chunks c FULL JOIN port.piece p ON p.old_id = c.chunk_id "
        "WHERE c.chunk_id IS NULL OR p.old_id IS NULL",
    )
    assert not _rows(
        old_database,
        "SELECT old_id FROM port.piece GROUP BY old_id HAVING count(*) <> 1",
    )
    assert not _rows(
        old_database,
        "SELECT r.id FROM core.record r WHERE "
        "(r.root IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record x WHERE x.id = r.root)) OR "
        "(r.parent IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record x WHERE x.id = r.parent)) OR "
        "(r.replaced_by IS NOT NULL AND NOT EXISTS (SELECT 1 FROM core.record x WHERE x.id = r.replaced_by)) OR "
        "r.hash IS DISTINCT FROM core._record_hash(r.type, r.title, r.text, r.data, r.blob)",
    )


def test_every_sql_postcondition_returns_no_rows_after_its_own_step(
    old_database: str,
) -> None:
    from precis.port.runner import Runner

    runner = Runner()
    for step in runner.steps:
        runner.run(old_database, step=step.step)
        for name, query in step.checks:
            assert _rows(old_database, query) == [], f"step {step.step:02d}: {name}"


def test_relation_pairs_have_one_stored_direction_and_keep_their_cycle_and_slot_rules(
    old_database: str,
) -> None:
    from precis.port.runner import Runner

    with _connect(old_database) as connection:
        connection.execute(
            "UPDATE relations SET functional = true, acyclic = true WHERE slug = 'draft-of'"
        )
        connection.execute(
            "UPDATE relations SET functional = false, acyclic = false WHERE slug = 'has-draft'"
        )
    pairs = _rows(
        old_database,
        "SELECT a.slug AS first, b.slug AS second, a.acyclic OR b.acyclic AS acyclic "
        "FROM relations a JOIN relations b ON b.slug = a.inverse_slug "
        'WHERE b.inverse_slug = a.slug AND a.slug COLLATE "C" < b.slug COLLATE "C"',
    )
    assert pairs
    Runner().run(old_database, step=1)
    for pair in pairs:
        names = _rows(
            old_database,
            "SELECT slug, inverse, acyclic FROM core.link_type WHERE slug = ANY(%s)",
            ([pair["first"], pair["second"]],),
        )
        assert len(names) == 2
        stored = [name for name in names if name["inverse"] is None]
        reverse = [name for name in names if name["inverse"] is not None]
        assert len(stored) == len(reverse) == 1, pair
        assert reverse[0]["inverse"] == stored[0]["slug"]
        assert all(name["acyclic"] == pair["acyclic"] for name in names)
    assert not _rows(
        old_database,
        "SELECT a.slug FROM core.link_type a JOIN core.link_type b ON b.slug = a.inverse "
        "WHERE b.inverse IS NOT NULL",
    )
    assert _rows(
        old_database,
        "SELECT slug, inverse, single FROM core.link_type "
        "WHERE slug IN ('draft-of', 'has-draft') ORDER BY slug",
    ) == [
        {"slug": "draft-of", "inverse": "has-draft", "single": False},
        {"slug": "has-draft", "inverse": None, "single": True},
    ]


def test_copying_records_emits_no_events_and_queues_no_derived_work(
    old_database: str,
) -> None:
    _run(old_database)
    # Namespace migrations own their initial events/work; the copy adds none.
    assert not _rows(old_database, "SELECT id FROM port.new_event")
    assert not _rows(old_database, "SELECT record FROM port.new_work")


def test_every_type_derives_only_artifacts_the_package_completes(
    old_database: str,
) -> None:
    """A write queues one work item per derive entry; a name nothing completes waits forever."""
    _run(old_database)
    names = _rows(
        old_database,
        "SELECT DISTINCT split_part(entry, '@', 1) AS name FROM core.type, unnest(derive) AS entry",
    )
    from precis.derive.loop import ARTIFACTS

    assert {row["name"] for row in names} == set(ARTIFACTS)
    daily = _rows(
        old_database,
        "SELECT slug, derive FROM core.type WHERE slug IN ('memory', 'todo') ORDER BY slug",
    )
    assert daily == [
        {"slug": slug, "derive": ["vector", "summary", "summary_vector@summary"]}
        for slug in ("memory", "todo")
    ]


def test_running_twice_does_nothing_the_second_time(old_database: str) -> None:
    from precis.port.runner import Runner

    runner = Runner()
    runner.run(old_database)
    before = _snapshot(old_database, ("public", "core", "port"))
    assert runner.run(old_database) == []
    assert _snapshot(old_database, ("public", "core", "port")) == before


def test_old_tables_keep_every_value_after_the_copy(old_database: str) -> None:
    before = _snapshot(old_database)
    _run(old_database)
    assert _snapshot(old_database) == before


def test_a_failed_step_rolls_back_its_rows_and_ledger_and_can_be_retried(
    old_database: str, tmp_path: Path
) -> None:
    from precis.port.runner import PortError, Runner

    directory = files("precis.port").joinpath("sql")
    for source in directory.iterdir():
        if source.name.endswith(".sql"):
            (tmp_path / source.name).write_text(
                source.read_text(encoding="utf-8"), encoding="utf-8"
            )
    runner = Runner(sql_dir=tmp_path)
    runner.run(old_database, step=1)
    second = next(tmp_path.glob("02_*.sql"))
    original = second.read_text(encoding="utf-8")
    assert "-- port:check" in original
    second.write_text(
        original.replace(
            "-- port:check",
            "CREATE TABLE port.constraint_probe (value integer CONSTRAINT positive_value CHECK (value > 0), "
            "a text, b text, c text, d text, e text, f text);\n"
            # The server cuts each quoted value at 64 characters, so the row needs
            # several long values for a DETAIL beyond the 300 the runner keeps.
            "INSERT INTO port.constraint_probe SELECT -1, x, x, x, x, x, x "
            "FROM repeat('x', 400) AS x;\n-- port:check",
            1,
        ),
        encoding="utf-8",
    )
    with pytest.raises(
        PortError, match="Step 02 failed and was rolled back"
    ) as refused:
        Runner(sql_dir=tmp_path).run(old_database, step=2)
    error = refused.value.__cause__
    assert isinstance(error, psycopg.errors.CheckViolation)
    message = str(refused.value)
    assert "SQLSTATE: 23514" in message
    assert f"message: {error.diag.message_primary}" in message
    assert "constraint: positive_value; table: constraint_probe" in message
    detail = error.diag.message_detail
    assert detail is not None and len(detail) > 300
    assert message.split("DETAIL: ", 1)[1].split("\nRepair", 1)[0] == detail[:300]
    # The module namespaces survive the failed copy transaction.
    assert not _rows(old_database, "SELECT id FROM port.copied_record")
    assert not _rows(old_database, "SELECT step FROM port.step WHERE step = 2")
    assert _rows(
        old_database, "SELECT to_regclass('port.constraint_probe') AS name"
    ) == [{"name": None}]
    second.write_text(original, encoding="utf-8")
    Runner(sql_dir=tmp_path).run(old_database)
    assert _rows(old_database, "SELECT id FROM core.record WHERE id = 1100") == [
        {"id": 1100}
    ]


def test_a_finished_steps_checksum_drift_refuses_without_changing_the_database(
    old_database: str,
    tmp_path: Path,
) -> None:
    from precis.port.runner import PortError, Runner

    Runner().run(old_database)
    before = _snapshot(old_database, ("public", "core", "port"))
    directory = files("precis.port").joinpath("sql")
    for source in directory.iterdir():
        if source.name.endswith(".sql"):
            (tmp_path / source.name).write_text(
                source.read_text(encoding="utf-8"), encoding="utf-8"
            )
    first = next(tmp_path.glob("01_*.sql"))
    first.write_text(
        first.read_text(encoding="utf-8") + "\n-- changed bytes\n", encoding="utf-8"
    )
    with pytest.raises(PortError, match=r"(?i)checksum") as refused:
        Runner(sql_dir=tmp_path).run(old_database)
    assert "restore" in str(refused.value).lower()
    assert _snapshot(old_database, ("public", "core", "port")) == before


def test_a_step_refuses_to_run_before_its_prerequisites(old_database: str) -> None:
    from precis.port.runner import PortError, Runner

    before = _snapshot(old_database, ("public", "core", "port"))
    with pytest.raises(PortError, match=r"(?i)step 01.*before.*02"):
        Runner().run(old_database, step=2)
    assert _snapshot(old_database, ("public", "core", "port")) == before


def test_status_is_read_only_before_and_after_a_run(old_database: str) -> None:
    from precis.port.runner import Runner

    runner = Runner()
    before = _snapshot(old_database, ("public", "core", "port"))
    pending = runner.status(old_database)
    assert [row.step for row in pending] == [step.step for step in runner.steps]
    assert all(row.finished is None for row in pending)
    assert _snapshot(old_database, ("public", "core", "port")) == before
    runner.run(old_database)
    before = _snapshot(old_database, ("public", "core", "port"))
    done = runner.status(old_database)
    assert all(row.started is not None and row.finished is not None for row in done)
    assert all(row.rows_written is not None and row.rows_written >= 0 for row in done)
    assert all(len(row.checksum) == 64 for row in done)
    assert _snapshot(old_database, ("public", "core", "port")) == before


@pytest.mark.parametrize("successor", [1100, "pw4999"])
def test_a_live_pathway_keeps_its_successor_in_data_without_a_redirect(
    old_database: str, capsys: pytest.CaptureFixture[str], successor: int | str
) -> None:
    data = {"superseded_by": successor, "science": "kept"}
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO kinds(slug, title) VALUES ('pathway', 'Pathway') ON CONFLICT DO NOTHING"
        )
        connection.execute(
            "INSERT INTO refs(ref_id, kind, title, meta) VALUES (1108, 'pathway', 'Live pathway', %s)",
            (Jsonb(data),),
        )
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT retired_at, replaced_by, data FROM core.record WHERE id = 1108",
    ) == [{"retired_at": None, "replaced_by": None, "data": data}]
    assert not _rows(
        old_database, "SELECT old_id FROM port.ref_successor WHERE old_id = 1108"
    )
    output = capsys.readouterr().out
    assert "02 live things naming a successor pathway: 1" in output
    assert "02 live things naming a successor memory: 0" in output


def test_a_retired_chain_stops_at_a_live_thing_that_names_its_own_successor(
    old_database: str,
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO kinds(slug, title) VALUES ('pathway', 'Pathway') ON CONFLICT DO NOTHING"
        )
        connection.execute(
            'UPDATE refs SET meta = \'{"superseded_by":"me1108"}\' WHERE ref_id = 1106'
        )
        connection.execute(
            "INSERT INTO refs(ref_id, kind, title, meta, retired_at) VALUES "
            "(1108, 'memory', 'Retired middle', '{\"superseded_by\":\"pw1109\"}', '2026-02-01T00:00:00Z'), "
            "(1109, 'pathway', 'First live thing', '{\"superseded_by\":\"me1101\"}', NULL)"
        )
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT old_id, new_id FROM port.ref_successor "
        "WHERE old_id IN (1106, 1108, 1109) ORDER BY old_id",
    ) == [{"old_id": old, "new_id": 1109} for old in (1106, 1108)]
    assert _rows(
        old_database,
        "SELECT id, replaced_by, data->>'superseded_by' AS successor FROM core.record "
        "WHERE id IN (1106, 1108, 1109) ORDER BY id",
    ) == [{"id": 1109, "replaced_by": None, "successor": "me1101"}]
    assert _rows(
        old_database,
        "SELECT value, record FROM core.alias WHERE scheme = 'handle' AND value IN ('me1106','me1108') ORDER BY value",
    ) == [{"value": f"me{old}", "record": 1109} for old in (1106, 1108)]


def test_a_successor_written_as_a_handle_is_followed_and_a_remark_stays_in_data(
    old_database: str,
) -> None:
    with _connect(old_database) as connection, connection.transaction():
        connection.execute(
            'UPDATE refs SET meta = \'{"superseded_by":"me1101"}\' WHERE ref_id = 1106'
        )
        connection.execute(
            "INSERT INTO refs (ref_id, kind, title, meta, retired_at, created_at, updated_at) VALUES "
            "(1108, 'memory', 'By number', '{\"superseded_by\":\"1101\"}', '2026-02-01T00:00:00Z', "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'), "
            "(1109, 'memory', 'With a remark', '{\"superseded_by\":\"empty cohort\"}', "
            "'2026-02-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )

    _run(old_database)

    with _connect(old_database) as connection:
        rows = connection.execute(
            "SELECT id, replaced_by, data->>'superseded_by' FROM core.record "
            "WHERE id IN (1106, 1108, 1109) ORDER BY id"
        ).fetchall()
    assert rows == []
    assert _rows(
        old_database,
        "SELECT value, record FROM core.alias WHERE scheme = 'handle' AND value IN ('me1106','me1108','me1109') ORDER BY value",
    ) == [{"value": f"me{old}", "record": 1101} for old in (1106, 1108)]


def test_the_copy_keeps_whole_job_and_content_rows_when_modules_were_applied_first(
    old_database: str,
) -> None:
    from mcp_dispatch_pg import Runner as CoreRunner

    from precis.modules import host_modules

    CoreRunner().migrate(old_database)
    with _connect(old_database) as connection:
        connection.execute("SELECT setval('core.record_id_seq', 100000, true)")
    CoreRunner(host_modules()).migrate(old_database)
    types = _rows(old_database, "SELECT * FROM core.type ORDER BY slug")
    links = _rows(old_database, "SELECT * FROM core.link_type ORDER BY slug")
    namespaces = _rows(old_database, "SELECT * FROM core.record ORDER BY id")
    work = _rows(old_database, "SELECT * FROM core.work ORDER BY record, artifact")
    events = _rows(old_database, "SELECT * FROM core.event ORDER BY id")
    _run(old_database)
    assert (
        _rows(
            old_database,
            "SELECT * FROM core.type WHERE slug = ANY(%s) ORDER BY slug",
            ([row["slug"] for row in types],),
        )
        == types
    )
    assert (
        _rows(
            old_database,
            "SELECT * FROM core.link_type WHERE slug = ANY(%s) ORDER BY slug",
            ([row["slug"] for row in links],),
        )
        == links
    )
    assert (
        _rows(
            old_database,
            "SELECT * FROM core.record WHERE id = ANY(%s) ORDER BY id",
            ([row["id"] for row in namespaces],),
        )
        == namespaces
    )
    assert (
        _rows(old_database, "SELECT * FROM core.work ORDER BY record, artifact") == work
    )
    assert (
        _rows(
            old_database,
            "SELECT * FROM core.event WHERE id = ANY(%s) ORDER BY id",
            ([row["id"] for row in events],),
        )
        == events
    )


def test_the_copy_installs_host_modules_and_reserves_legacy_ids_before_namespaces(
    old_database: str,
) -> None:
    old = _rows(
        old_database,
        "SELECT ref_id, title FROM refs ORDER BY ref_id LIMIT 1",
    )[0]
    highest = _rows(
        old_database,
        "SELECT greatest((SELECT max(ref_id) FROM refs), "
        "(SELECT max(chunk_id) FROM chunks)) AS id",
    )[0]["id"]
    _run(old_database)
    assert _rows(
        old_database, "SELECT title FROM core.record WHERE id = %s", (old["ref_id"],)
    ) == [{"title": old["title"]}]
    assert {
        row["module"]
        for row in _rows(old_database, "SELECT DISTINCT module FROM core.migration")
    } == {"core", "job", "precis_content"}
    assert all(
        row["record"] > highest
        for row in _rows(
            old_database, "SELECT record FROM core.alias WHERE scheme = 'tag'"
        )
    )


def test_job_pieces_use_module_codes_and_only_thing_slug_collisions_get_a_suffix(
    old_database: str,
) -> None:
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO chunk_kinds (slug) VALUES ('memory'), ('job_summary'), ('job_result') "
            "ON CONFLICT DO NOTHING"
        )
    _run(old_database)
    assert _rows(
        old_database,
        "SELECT old_type, new_type, code FROM port.piece_type "
        "WHERE old_type IN ('job_summary', 'job_result') ORDER BY old_type",
    ) == [
        {"old_type": "job_result", "new_type": "job_result", "code": "jr"},
        {"old_type": "job_summary", "new_type": "job_summary", "code": "js"},
    ]
    assert not _rows(
        old_database,
        "SELECT slug FROM core.type WHERE slug IN ('job_summary_piece', 'job_result_piece')",
    )
    assert _rows(
        old_database, "SELECT new_type FROM port.piece_type WHERE old_type = 'memory'"
    ) == [{"new_type": "memory_piece"}]


def test_differing_registry_rows_are_kept_and_their_columns_are_listed(
    old_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcp_dispatch_pg import Runner as CoreRunner

    from precis.modules import host_modules
    from precis.port.runner import Runner

    CoreRunner().migrate(old_database)
    with _connect(old_database) as connection:
        connection.execute("SELECT setval('core.record_id_seq', 100000, true)")
    CoreRunner(host_modules()).migrate(old_database)
    with _connect(old_database) as connection:
        connection.execute("UPDATE core.type SET history = false WHERE slug = 'memory'")
        connection.execute(
            "UPDATE core.link_type SET acyclic = true WHERE slug = 'cites'"
        )
        connection.execute(
            "INSERT INTO core.actor (slug, description) VALUES "
            "('fixture-author', 'Keep me'), ('memory-author', 'Keep inferred authors too')"
        )
        connection.execute(
            "INSERT INTO core.embedder (name, dim) SELECT name, dim + 1 FROM public.embedders"
        )
        connection.execute(
            "UPDATE core.record SET data = '{\"single\":false}', "
            "hash = core._record_hash(type, title, text, '{\"single\":false}', blob) "
            "WHERE title = 'STATUS'"
        )
    Runner().run(old_database, step=1)
    kept = {
        (row["registry"], row["slug"]): row["columns"]
        for row in _rows(old_database, "SELECT * FROM port.registry_kept")
    }
    assert "history" in kept["core.type", "memory"]
    assert "acyclic" in kept["core.link_type", "cites"]
    assert "description" in kept["core.actor", "fixture-author"]
    assert "description" in kept["core.actor", "memory-author"]
    assert "data" in kept["tag namespace", "STATUS"]
    assert any(
        registry == "core.embedder" and columns == ["dim"]
        for (registry, _), columns in kept.items()
    )
    assert _rows(
        old_database, "SELECT history FROM core.type WHERE slug = 'memory'"
    ) == [{"history": False}]
    assert _rows(
        old_database, "SELECT acyclic FROM core.link_type WHERE slug = 'cites'"
    ) == [{"acyclic": True}]
    Runner().run(old_database)
    assert _rows(
        old_database,
        "SELECT data FROM core.record WHERE title = 'STATUS' AND root IS NULL",
    ) == [{"data": {"single": False}}]
    Runner().status(old_database)
    assert (
        f"registry rows kept with differences: {len(kept)}" in capsys.readouterr().out
    )


def test_status_names_a_missing_host_module_migration_without_changing_rows(
    old_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from mcp_dispatch_pg import Runner as CoreRunner

    from precis.port.runner import Runner

    CoreRunner().migrate(old_database)
    before = _snapshot(old_database, ("public", "core"))
    Runner().status(old_database)
    output = capsys.readouterr().out
    assert "migration job/0001_tables: pending" in output
    assert "migration precis_content/0001_memory: pending" in output
    assert _snapshot(old_database, ("public", "core")) == before


def test_existing_namespace_id_collisions_refuse_without_moving_either_identity(
    old_database: str,
) -> None:
    from mcp_dispatch_pg import Runner as CoreRunner

    from precis.modules import host_modules
    from precis.port.runner import PortError, Runner

    CoreRunner(host_modules()).migrate(old_database)
    namespace = _rows(old_database, "SELECT min(id) AS id FROM core.record")[0]["id"]
    with _connect(old_database) as connection:
        connection.execute(
            "INSERT INTO refs (ref_id, kind, title) VALUES (%s, 'memory', 'Legacy identity') "
            "ON CONFLICT DO NOTHING",
            (namespace,),
        )
    before = _snapshot(old_database, ("public", "core", "port"))
    with pytest.raises(PortError, match="namespace ids overlap legacy ids"):
        Runner().run(old_database)
    assert _snapshot(old_database, ("public", "core", "port")) == before
