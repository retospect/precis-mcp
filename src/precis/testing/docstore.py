"""Document-store factories for a plugin's own pytest contract tests.

Load ``precis.testing`` as a pytest plugin and request ``document_store``
to receive ``(make, api)`` for memory, directory and core records. Only
the record parameter opens a database; it creates and drops its own scratch
database with Runner rather than applying the existing precis migrations.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Runner
from psycopg import sql
from psycopg.conninfo import make_conninfo

import precis.docstore as api
from precis.modules import host_modules
from precis.utils.db import with_tcp_keepalive

from .db import PG_TEST_DSN


@pytest.fixture
def docstore_connection() -> Iterator[psycopg.Connection[Any]]:
    """An independently migrated scratch core database, never the existing store.

    As with fresh_db, an unreachable test server skips its tests. The URL
    selects a server only: all writes use a newly generated database name.
    Credentials and connection details are deliberately absent from errors.
    """
    address = os.environ.get("MCP_DISPATCH_PG_TEST_URL") or PG_TEST_DSN
    database = "precis_test_docstore_" + uuid.uuid4().hex
    admin_address = make_conninfo(address, dbname="postgres", connect_timeout=2)
    try:
        admin = psycopg.connect(
            with_tcp_keepalive(admin_address), autocommit=True, connect_timeout=2
        )
    except psycopg.OperationalError:
        pytest.skip(
            "postgres unreachable; set MCP_DISPATCH_PG_TEST_URL or PRECIS_TEST_PG_URL to run document-store tests"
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
            Runner(host_modules(only=())).migrate(scratch)
            with psycopg.connect(scratch, connect_timeout=2) as connection:
                connection.execute(
                    "INSERT INTO core.actor (slug) VALUES ('writer'), ('editor')"
                )
                connection.execute(
                    "INSERT INTO core.type (slug, code, module, history) VALUES "
                    "('file', 'fi', 'docstore-test', true), "
                    "('design', 'de', 'docstore-test', true)"
                )
                connection.commit()
                connection.execute("SELECT 1")
                try:
                    yield connection
                finally:
                    connection.rollback()
        finally:
            # Connections above are closed before dropping the scratch DB.
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database)))


@pytest.fixture(params=["memory", "directory", "record"])
def document_store(
    request: pytest.FixtureRequest, tmp_path: Path
) -> tuple[Callable[[], api.DocumentStore], ModuleType]:
    """Yield the factory and public API for each available document backend."""
    if request.param == "memory":
        return api.MemoryStore, api
    if request.param == "directory":

        def make_directory() -> api.DirectoryStore:
            return api.DirectoryStore(tmp_path / uuid.uuid4().hex, create=True)

        return make_directory, api
    connection = request.getfixturevalue("docstore_connection")
    return lambda: api.RecordStore(
        connection, prefix=uuid.uuid4().hex, actor="writer"
    ), api


def design_documents(
    documents: api.DocumentStore, namespace: api.Namespace
) -> api.DesignDocuments:
    """Give an in-process plugin test document storage and numbered designs."""
    return api.DesignDocuments(documents, namespace, api.MemoryThings())
