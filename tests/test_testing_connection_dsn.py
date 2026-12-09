"""precis.testing.db.connection_dsn reaches the same database, password included (gr8888276)."""

from __future__ import annotations

import ast
import warnings
from pathlib import Path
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


ROOT = Path(__file__).resolve().parents[1]
#: The one place allowed to read ``.info.dsn``: the helper that adds the password back.
_HELPER = Path("src/precis/testing/db.py")


def _info_dsn_reads(path: Path) -> list[int]:
    """Lines where ``<anything>.info.dsn`` is read in this file's source."""
    with warnings.catch_warnings():
        # Other files' invalid string escapes are not this scan's business.
        warnings.simplefilter("ignore", SyntaxWarning)
        tree = ast.parse(path.read_text(encoding="utf-8"))
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr == "dsn"
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "info"
    ]


def test_no_test_opens_a_second_connection_from_info_dsn() -> None:
    """``connection.info.dsn`` drops the password, so a second connection made
    from it fails with ``fe_sendauth: no password supplied`` wherever the test
    database needs one (the gate does, a laptop often does not). Every test and
    test helper goes through :func:`connection_dsn` (gr8888276, gr8888353)."""
    found = [
        f"{path.relative_to(ROOT)}:{line}"
        for base in ("tests", "src/precis/testing")
        for path in sorted((ROOT / base).rglob("*.py"))
        if path.relative_to(ROOT) != _HELPER
        for line in _info_dsn_reads(path)
    ]
    assert not found, (
        f"use precis.testing.db.connection_dsn(conn), not .info.dsn: {found}"
    )
