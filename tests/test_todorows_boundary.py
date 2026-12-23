"""Pin the content SQL boundary and caller-owned connection lifecycle."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.test_content_sql_ratchet import scan_source

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/precis/todorows"
# Two slice writer samples: an open todo, and an open gripe with an open fix todo.
TODOROWS_STATEMENTS = 376


def test_statement_count() -> None:
    """Count the package with the content SQL scanner's exemption bypassed."""
    counts = {
        path.name: len(
            scan_source(f"todorows/{path.name}", path.read_text(encoding="utf-8"))
        )
        for path in sorted(PACKAGE.rglob("*.py"))
    }
    assert sum(counts.values()) == TODOROWS_STATEMENTS, counts


@pytest.mark.parametrize("path", sorted(PACKAGE.rglob("*.py")), ids=lambda p: p.name)
def test_connection_lifecycle_stays_with_caller(path: Path) -> None:
    """SQL helpers cannot open connections or control transactions."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        method = node.func
        owner = method.value
        if (
            method.attr in {"commit", "rollback", "transaction"}
            or (
                method.attr == "connection"
                and (
                    (isinstance(owner, ast.Name) and owner.id == "pool")
                    or (isinstance(owner, ast.Attribute) and owner.attr == "pool")
                )
            )
            or (
                method.attr == "connect"
                and isinstance(owner, ast.Name)
                and owner.id == "psycopg"
            )
        ):
            violations.append(f"{path.name}:{node.lineno}: {ast.unparse(method)}")
    assert not violations, "\n".join(violations)
