"""Service access and module upgrades on disposable copy databases."""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import psycopg
import pytest
from mcp_dispatch_pg.migrate import Migration, Module, Status
from mcp_dispatch_pg.migrate import Runner as CoreRunner
from psycopg import sql

from precis.cli.migrate import run
from precis.content import bind
from precis.modules import grant_service_roles, host_modules
from precis.port.runner import conninfo
from precis.store import Migrator
from tests.test_port_copy import _connect
from tests.test_port_copy import copy_database as copy_database
from tests.test_port_copy import old_database as old_database


@pytest.fixture
def service_roles(old_database: str) -> None:
    """Both roles exist (cluster-wide, never dropped)."""
    with _connect(old_database) as connection:
        connection.execute(
            "DO $$ BEGIN "
            "IF pg_catalog.to_regrole('agent_rw') IS NULL THEN "
            "CREATE ROLE agent_rw NOLOGIN; END IF; "
            "IF pg_catalog.to_regrole('agent_ro') IS NULL THEN "
            "CREATE ROLE agent_ro NOLOGIN; END IF; END $$"
        )


@pytest.fixture
def service_connection(copy_database: str) -> Iterator[psycopg.Connection[Any]]:
    CoreRunner(host_modules()).migrate(copy_database)
    with _connect(copy_database) as connection:
        connection.execute(
            "DO $$ BEGIN "
            "IF pg_catalog.to_regrole('agent_rw') IS NULL THEN "
            "CREATE ROLE agent_rw NOLOGIN; END IF; "
            "IF pg_catalog.to_regrole('agent_ro') IS NULL THEN "
            "CREATE ROLE agent_ro NOLOGIN; END IF; END $$"
        )
        connection.execute("CREATE SEQUENCE job.grants_probe_seq")
        # A clone can inherit defaults; establish an ungranted starting point.
        for schema in ("core", "job"):
            connection.execute(
                sql.SQL("REVOKE ALL ON SCHEMA {} FROM agent_rw, agent_ro").format(
                    sql.Identifier(schema)
                )
            )
            connection.execute(
                sql.SQL(
                    "REVOKE ALL ON ALL TABLES IN SCHEMA {} FROM agent_rw, agent_ro"
                ).format(sql.Identifier(schema))
            )
            connection.execute(
                sql.SQL(
                    "REVOKE ALL ON ALL SEQUENCES IN SCHEMA {} FROM agent_rw, agent_ro"
                ).format(sql.Identifier(schema))
            )
        connection.execute("INSERT INTO core.actor (slug) VALUES ('grants-test')")
        connection.execute("CREATE SCHEMA port_grants_probe")
        connection.execute("CREATE TABLE port_grants_probe.probe (id integer)")
        connection.execute(
            "REVOKE ALL ON port_grants_probe.probe FROM agent_rw, agent_ro"
        )
        yield connection


@contextmanager
def _role(connection: psycopg.Connection[Any], role: str) -> Iterator[None]:
    connection.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
    try:
        yield
    finally:
        connection.execute("RESET ROLE")


def _acl(connection: psycopg.Connection[Any]) -> list[tuple[Any, ...]]:
    return connection.execute(
        "SELECT n.nspname, n.nspacl::text, c.relname, c.relacl::text "
        "FROM pg_catalog.pg_namespace n "
        "LEFT JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid "
        "WHERE n.nspname IN ('core', 'job', 'port_grants_probe') "
        "ORDER BY n.nspname, c.relname"
    ).fetchall()


def test_grants_sql_limits_schemas_roles_and_privileges() -> None:
    source = files("precis").joinpath("grants.sql").read_text(encoding="utf-8")
    assert not re.search(r"\b(EXECUTE|REVOKE)\b|DEFAULT\s+PRIVILEGES", source, re.I)
    assert not re.search(r"\bsearch_path\b", source, re.I)
    assert set(re.findall(r"\bTO\s+(\w+)\s*;", source, re.I)) == {
        "agent_rw",
        "agent_ro",
    }
    assert set(re.findall(r"to_regrole\('([^']+)'\)", source)) == {
        "agent_rw",
        "agent_ro",
    }
    assert set(re.findall(r"to_regnamespace\('([^']+)'\)", source)) == {
        "core",
        "job",
    }
    assert set(re.findall(r"to_regclass\('([^']+)'\)", source)) == {"port.step"}
    assert set(re.findall(r"\bON\s+(?:SCHEMA|TABLE)\s+port\b[.\w]*", source)) == {
        "ON SCHEMA port",
        "ON TABLE port.step",
    }


def test_grants_borrow_the_connection_without_transaction_control() -> None:
    connection = MagicMock()
    grant_service_roles(connection)
    connection.execute.assert_called_once_with(
        files("precis").joinpath("grants.sql").read_text(encoding="utf-8")
    )
    connection.commit.assert_not_called()
    connection.transaction.assert_not_called()


@pytest.mark.db
def test_service_access_requires_the_grants_step(
    service_connection: psycopg.Connection[Any],
) -> None:
    connection = service_connection
    with _role(connection, "agent_rw"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT id FROM core.record LIMIT 1")

    grant_service_roles(connection)
    with _role(connection, "agent_rw"):
        connection.execute("SELECT id FROM core.record LIMIT 1")
        memory = bind(connection, actor="grants-test").put(
            "memory", title="Service write", text="A granted write"
        )
        assert memory.title == "Service write"

    with _role(connection, "agent_ro"):
        assert connection.execute(
            "SELECT title FROM core.record WHERE id = %s", (memory.id,)
        ).fetchone() == ("Service write",)
        connection.execute("SELECT id FROM job.run LIMIT 1")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "INSERT INTO core.record (type, title, created_by) "
                "VALUES ('memory', 'Refused', 'grants-test')"
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            bind(connection, actor="grants-test").put("memory", title="Refused put")


@pytest.mark.db
def test_grants_are_idempotent_and_exclude_unlisted_schemas(
    service_connection: psycopg.Connection[Any],
) -> None:
    connection = service_connection
    grant_service_roles(connection)
    before = _acl(connection)
    grant_service_roles(connection)
    assert _acl(connection) == before
    probe = connection.execute(
        "SELECT 'port_grants_probe.probe'::pg_catalog.regclass::oid"
    ).fetchone()
    assert probe is not None
    for role in ("agent_rw", "agent_ro"):
        with _role(connection, role):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                connection.execute("SELECT id FROM port_grants_probe.probe")
            assert connection.execute(
                "SELECT pg_catalog.has_table_privilege(current_user, %s::oid, 'SELECT')",
                (probe[0],),
            ).fetchone() == (False,)


@pytest.mark.db
@pytest.mark.parametrize("role", ["agent_rw", "agent_ro"])
def test_all_table_and_sequence_privileges(
    service_connection: psycopg.Connection[Any], role: str
) -> None:
    connection = service_connection
    grant_service_roles(connection)
    table_privileges = ["SELECT", "INSERT", "UPDATE", "DELETE"]
    sequence_privileges = ["USAGE", "SELECT", "UPDATE"]
    with _role(connection, role):
        for table in ("core.record", "job.run"):
            for privilege in table_privileges:
                assert connection.execute(
                    "SELECT pg_catalog.has_table_privilege(current_user, %s, %s)",
                    (table, privilege),
                ).fetchone() == (role == "agent_rw" or privilege == "SELECT",)
        for sequence in ("core.record_id_seq", "job.grants_probe_seq"):
            for privilege in sequence_privileges:
                assert connection.execute(
                    "SELECT pg_catalog.has_sequence_privilege(current_user, %s, %s)",
                    (sequence, privilege),
                ).fetchone() == (role == "agent_rw" or privilege == "SELECT",)


@pytest.mark.db
def test_rerunning_grants_covers_new_tables(
    service_connection: psycopg.Connection[Any],
) -> None:
    connection = service_connection
    grant_service_roles(connection)
    connection.execute("CREATE TABLE job.grants_later (id integer)")
    # Remove any inherited defaults so this checks the repeat step itself.
    connection.execute("REVOKE ALL ON job.grants_later FROM agent_rw, agent_ro")
    with _role(connection, "agent_rw"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("SELECT id FROM job.grants_later")
    grant_service_roles(connection)
    with _role(connection, "agent_rw"):
        connection.execute("INSERT INTO job.grants_later VALUES (1)")
    with _role(connection, "agent_ro"):
        assert connection.execute("SELECT id FROM job.grants_later").fetchall() == [
            (1,)
        ]


@pytest.mark.db
def test_absent_schemas_are_ignored(copy_database: str) -> None:
    with _connect(copy_database) as connection:
        grant_service_roles(connection)
        assert connection.execute(
            "SELECT pg_catalog.to_regnamespace('core'), "
            "pg_catalog.to_regnamespace('job')"
        ).fetchone() == (None, None)


@pytest.fixture
def legacy_migrations_only(old_database: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Copy tests start at 9.0.1. Grant tests need a current, fully applied
    # legacy ledger so only the module migrations can be pending.
    directory = Path(str(files("precis").joinpath("migrations")))

    def migrator(dsn: str, *, use_baseline: bool = True) -> Migrator:
        return Migrator(dsn, directory)

    migrator(old_database).apply_all()
    monkeypatch.setattr("precis.store.migrate.packaged_migrator", migrator)


@pytest.fixture
def pending_module_database(
    old_database: str,
    legacy_migrations_only: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, list[Module]]:
    """The new layout installed, plus one registered module file not yet applied."""
    installed = host_modules()
    CoreRunner(installed).migrate(old_database)
    directory = tmp_path / "grants_probe"
    directory.mkdir()
    (directory / "0001_table.sql").write_text(
        "CREATE TABLE job.grants_probe (id bigint PRIMARY KEY);\n", encoding="utf-8"
    )
    modules = [*installed, Module("grants_probe", directory, requires=("core", "job"))]
    monkeypatch.setattr("precis.modules.host_modules", lambda **_: modules)
    return old_database, modules


def _args(address: str, *, dry_run: bool = False) -> argparse.Namespace:
    return argparse.Namespace(database_url=address, dry_run=dry_run, from_scratch=True)


@pytest.mark.parametrize("dry_run", [False, True])
def test_module_migration_preserves_connection_options_and_checks_owner_first(
    dry_run: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from psycopg.conninfo import conninfo_to_dict

    address = "dbname=example options='-c role=owner_role -c lock_timeout=9s'"
    connection = MagicMock()
    connect = MagicMock()
    connect.return_value.__enter__.return_value = connection
    monkeypatch.setattr("psycopg.connect", connect)
    monkeypatch.setattr("precis.port.runner.Runner._exists", lambda *args: True)
    legacy = MagicMock()
    legacy.pending.return_value = []
    monkeypatch.setattr(
        "precis.store.migrate.packaged_migrator", lambda *a, **k: legacy
    )
    migration = Migration("job", 6, "events_derive", "", "")
    modules = MagicMock()
    modules.status.return_value = [Status(migration, applied=False)]
    events: list[str] = []

    def owner(*args: Any, **kwargs: Any) -> None:
        events.append("owner")

    def apply(target: str) -> list[Migration]:
        events.append("migrate")
        return [migration]

    def grant(borrowed: psycopg.Connection[Any]) -> None:
        assert borrowed is connection
        events.append("grants")

    modules.migrate.side_effect = apply
    monkeypatch.setattr("mcp_dispatch_pg.migrate.Runner", lambda _: modules)
    monkeypatch.setattr("precis.store.ownership.owner_refusal", owner)
    monkeypatch.setattr("precis.modules.grant_service_roles", grant)
    run(_args(address, dry_run=dry_run))
    operation = modules.status if dry_run else modules.migrate
    operation.assert_called_once()
    target = operation.call_args.args[0]
    assert str(conninfo_to_dict(target)["options"]).endswith(
        "-c role=owner_role -c lock_timeout=9s"
    )
    connect.assert_called_once_with(target, autocommit=True, connect_timeout=15)
    legacy.apply_all.assert_not_called()
    assert events == ([] if dry_run else ["owner", "migrate", "grants"])
    output = capsys.readouterr().out
    assert (
        f"migration job/0006_events_derive: {'pending' if dry_run else 'applied'}"
        in output
    )
    assert ("service roles granted" in output) is not dry_run


@pytest.mark.db
def test_migrate_applies_pending_module_and_grants(
    pending_module_database: tuple[str, list[Module]],
    service_roles: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    address, modules = pending_module_database
    run(_args(address))
    output = capsys.readouterr().out
    assert "migration grants_probe/0001_table: applied" in output
    assert "migrate: service roles granted on core, job" in output
    assert all(s.applied for s in CoreRunner(modules).status(address))
    # The grants follow the migrations, so a table added just now is covered.
    with _connect(address) as connection:
        assert connection.execute(
            "SELECT pg_catalog.has_table_privilege('agent_rw', 'job.grants_probe', 'INSERT'), "
            "pg_catalog.has_table_privilege('agent_ro', 'job.grants_probe', 'SELECT'), "
            "pg_catalog.has_table_privilege('agent_ro', 'job.grants_probe', 'INSERT')"
        ).fetchone() == (True, True, False)
    # Refresh the grants even when neither migration ledger has pending files.
    run(_args(address))
    assert "migrate: service roles granted on core, job" in capsys.readouterr().out


@pytest.mark.db
def test_migrate_dry_run_lists_module_without_applying(
    pending_module_database: tuple[str, list[Module]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    address, modules = pending_module_database
    with _connect(address) as connection:
        before = _acl(connection)
    run(_args(address, dry_run=True))
    output = capsys.readouterr().out
    assert "migration grants_probe/0001_table: pending" in output
    assert "service roles granted" not in output
    assert [
        (s.migration.module, s.migration.version)
        for s in CoreRunner(modules).status(address)
        if not s.applied
    ] == [("grants_probe", 1)]
    with _connect(address) as connection:
        assert _acl(connection) == before
        assert connection.execute(
            "SELECT pg_catalog.to_regclass('job.grants_probe')"
        ).fetchone() == (None,)


@pytest.mark.db
@pytest.mark.parametrize("dry_run", [False, True])
def test_migrate_without_core_keeps_the_legacy_behavior(
    old_database: str,
    legacy_migrations_only: None,
    dry_run: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run(_args(old_database, dry_run=dry_run))
    assert capsys.readouterr().out == "migrate: nothing to apply\n"
    with _connect(old_database) as connection:
        assert connection.execute(
            "SELECT pg_catalog.to_regnamespace('core')"
        ).fetchone() == (None,)


@pytest.mark.db
def test_migrate_checks_owner_when_only_modules_are_pending(
    pending_module_database: tuple[str, list[Module]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address, modules = pending_module_database
    # Exercise refusal without changing the owner of the fixture's old tables.
    refusal = MagicMock(return_value="owner credentials required")
    monkeypatch.setattr("precis.store.ownership.owner_refusal", refusal)
    with pytest.raises(
        SystemExit, match="owner credentials required.*Nothing was applied"
    ):
        run(_args(address))
    refusal.assert_called_once()
    assert [
        (s.migration.module, s.migration.version)
        for s in CoreRunner(modules).status(address)
        if not s.applied
    ] == [("grants_probe", 1)]


def test_module_conninfo_preserves_operator_options() -> None:
    from psycopg.conninfo import conninfo_to_dict

    options = str(
        conninfo_to_dict(
            conninfo("dbname=example options='-c role=owner_role -c lock_timeout=9s'")
        )["options"]
    )
    assert options.endswith("-c role=owner_role -c lock_timeout=9s")
