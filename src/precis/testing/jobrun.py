"""Scratch databases for job module contract tests, shared across test files."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Runner
from psycopg import sql
from psycopg.conninfo import make_conninfo

from precis import jobrun as api
from precis.testing.db import PG_TEST_DSN


@dataclass(frozen=True)
class _Database:
    address: str
    applied: tuple[str, ...]

    @contextmanager
    def connect(self, *, lock_timeout: int = 1000) -> Iterator[psycopg.Connection[Any]]:
        # Every writer is exercised with no application schema on search_path.
        with psycopg.connect(
            self.address,
            options=(
                "-csearch_path=pg_catalog -cstatement_timeout=10000 "
                f"-clock_timeout={lock_timeout}"
            ),
        ) as connection:
            yield connection


@pytest.fixture
def job_database() -> Iterator[_Database]:
    """Own one empty database and allow concurrent connections to that database."""
    address = os.environ.get("MCP_DISPATCH_PG_TEST_URL") or PG_TEST_DSN
    database = "precis_test_jobrun_" + uuid.uuid4().hex
    try:
        admin = psycopg.connect(
            make_conninfo(address, dbname="postgres", connect_timeout=2),
            autocommit=True,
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
            scratch = make_conninfo(address, dbname=database, connect_timeout=2)
            applied = Runner([api.MODULE]).migrate(scratch)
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
