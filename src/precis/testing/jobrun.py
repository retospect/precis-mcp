"""Scratch databases for job module contract tests, shared across test files."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Runner
from psycopg import sql
from psycopg.conninfo import make_conninfo

from precis import jobapi
from precis import jobrun as api
from precis.modules import host_modules
from precis.testing.db import PG_TEST_DSN
from precis.utils.db import with_tcp_keepalive


@pytest.fixture
def job_store_connection(
    content_db: psycopg.Connection[Any],
) -> Iterator[psycopg.Connection[Any]]:
    """Install job and content beside the store on its disposable test clone."""
    from precis.testing import db

    # Content first, through `content_db`: naming that fixture makes the
    # session build its template with the current core, and the content
    # connection resets what its own migration seeds when an earlier test
    # dropped core. The job module goes on after.
    Runner(host_modules(only=("job", "precis_content"))).migrate(
        with_tcp_keepalive(make_conninfo(db._active_dsn(), connect_timeout=5))
    )
    yield content_db


@pytest.fixture
def job_run_enabled(
    job_store_connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Select runs and reject legacy job writes on this test database only."""
    from precis.testing import job_guard as guard

    connection = job_store_connection
    guard.refuse_job_row_writes(connection)
    connection.commit()
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    # Tests may run the switch while a stand-in is open; production may not.
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    try:
        yield
    finally:
        connection.rollback()
        guard.allow_job_row_writes(connection)
        connection.commit()


def seed_run_fields(
    connection: psycopg.Connection[Any], number: int, **values: Any
) -> None:
    """Set deterministic read-test fields unavailable through the SQL writers.

    Writers deliberately choose their own timestamps. Read conformance tests
    align these with the legacy writer's timestamps, and exercise retained
    state combinations that normal transitions would immediately clear.
    """
    from dataclasses import fields

    from psycopg.types.json import Jsonb

    allowed = {field.name for field in fields(api.Run)} - {"id", "claimed_by"}
    if not values or set(values) - allowed:
        raise ValueError("Pass named Run fields other than id and claimed_by")
    assignments = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(column)) for column in values
    )
    json_fields = {
        "params",
        "requires",
        "wake",
        "reserved",
        "handle",
        "footprint",
        "data",
    }
    parameters = [
        Jsonb(value) if column in json_fields and value is not None else value
        for column, value in values.items()
    ]
    connection.execute(
        sql.SQL("UPDATE job.run SET {} WHERE id = %s").format(assignments),
        (*parameters, number),
    )


def seed_event_time(connection: psycopg.Connection[Any], number: int, at: Any) -> None:
    """Align a writer-created core event with its legacy chunk's timestamp."""
    connection.execute("UPDATE core.event SET at = %s WHERE id = %s", (at, number))


def seed_actor(connection: psycopg.Connection[Any], actor: str) -> None:
    """Register an actor used by the legacy-to-core event comparison."""
    connection.execute(
        "INSERT INTO core.actor (slug) VALUES (%s) ON CONFLICT DO NOTHING", (actor,)
    )


def seed_holder_beat(connection: psycopg.Connection[Any], holder: Any) -> None:
    """Advertise a holder restart without acquiring a job's lease."""
    connection.execute(
        "SELECT core.holder_beat(ROW(%s, %s, %s)::core.holder)",
        (holder.host, holder.process, holder.boot),
    )


def seed_legacy_state(
    store: Any, connection: psycopg.Connection[Any], number: int, state: str
) -> None:
    """Give legacy read tests a state without embedding tag SQL in a test."""
    from precis.store.types import Tag

    store.add_tag(
        number,
        Tag.closed("STATUS", state),
        set_by="system",
        replace_prefix=True,
        conn=connection,
    )


def seed_legacy_extra_state(
    store: Any, connection: psycopg.Connection[Any], number: int, state: str
) -> None:
    """Add a second STATUS tag beside the one an old row already carries."""
    from precis.store.types import Tag

    store.add_tag(number, Tag.closed("STATUS", state), set_by="system", conn=connection)


def seed_legacy_times(
    connection: psycopg.Connection[Any],
    number: int,
    *,
    created_at: datetime | None = None,
    status_at: datetime | None = None,
    finished_at: datetime | None = None,
    tag_at: tuple[str, datetime] | None = None,
) -> None:
    """Set old row times, with finished_at exercising the absent-meta fallback.

    Waiting and unstamped running times live on the STATUS tag. A terminal
    row without meta.finished_at uses updated_at (then created_at).
    ``tag_at=(value, at)`` pins one named tag's ``ref_tags.created_at``.
    """
    if created_at is not None:
        connection.execute(
            "UPDATE refs SET created_at = %s WHERE ref_id = %s", (created_at, number)
        )
    if status_at is not None:
        connection.execute(
            "UPDATE ref_tags SET created_at = %s WHERE ref_id = %s "
            "AND tag_id IN (SELECT tag_id FROM tags WHERE namespace = 'STATUS')",
            (status_at, number),
        )
    if finished_at is not None:
        connection.execute(
            "UPDATE refs SET meta = meta - 'finished_at', updated_at = %s "
            "WHERE ref_id = %s",
            (finished_at, number),
        )
    if tag_at is not None:
        value, at = tag_at
        connection.execute(
            "UPDATE ref_tags SET created_at = %s WHERE ref_id = %s "
            "AND tag_id IN (SELECT tag_id FROM tags WHERE value = %s)",
            (at, number, value),
        )


@dataclass(frozen=True)
class _Database:
    address: str
    applied: tuple[str, ...]

    @contextmanager
    def connect(self, *, lock_timeout: int = 1000) -> Iterator[psycopg.Connection[Any]]:
        # Every writer is exercised with no application schema on search_path.
        with psycopg.connect(
            with_tcp_keepalive(self.address),
            options=(
                "-csearch_path=pg_catalog -cstatement_timeout=10000 "
                f"-clock_timeout={lock_timeout}"
            ),
            connect_timeout=5,
        ) as connection:
            # A plain worker debit still needs a negative owner lookup. Keep
            # the stub private to this connection and retain the catalog-only
            # path. Actual claim holds use the complete application fixture.
            connection.execute(
                "CREATE TEMP TABLE resource_slot_holds (holder text NOT NULL)"
            )
            connection.commit()
            yield connection


@pytest.fixture
def job_database() -> Iterator[_Database]:
    """Own one empty database and allow concurrent connections to that database."""
    address = os.environ.get("MCP_DISPATCH_PG_TEST_URL") or PG_TEST_DSN
    database = "precis_test_jobrun_" + uuid.uuid4().hex
    try:
        admin = psycopg.connect(
            with_tcp_keepalive(
                make_conninfo(address, dbname="postgres", connect_timeout=2)
            ),
            autocommit=True,
            connect_timeout=2,
        )
    except psycopg.OperationalError:
        pytest.skip(
            "postgres unreachable; set MCP_DISPATCH_PG_TEST_URL or PRECIS_TEST_PG_URL to run job-run tests"
        )
    with admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                sql.Identifier(database)
            )
        )
        try:
            scratch = with_tcp_keepalive(
                make_conninfo(address, dbname=database, connect_timeout=2)
            )
            applied = Runner(host_modules(only=("job",))).migrate(scratch)
            result = _Database(scratch, tuple(m.module for m in applied))
            with result.connect() as connection:
                connection.execute(
                    "INSERT INTO core.actor (slug) VALUES ('writer'), ('editor')"
                )
            yield result
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


@pytest.fixture
def job_connection(job_database: _Database) -> Iterator[psycopg.Connection[Any]]:
    with job_database.connect() as connection:
        yield connection
