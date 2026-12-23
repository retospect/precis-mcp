"""Every worker-held transition goes through the run state API."""

from __future__ import annotations

import ast
from pathlib import Path


def _status_call_count(source: str) -> int:
    count = 0
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or len(node.args) < 3:
            continue
        name = (
            node.func.id
            if isinstance(node.func, ast.Name)
            else node.func.attr
            if isinstance(node.func, ast.Attribute)
            else None
        )
        if name in {"set_status", "_set_status"}:
            count += 1
    return count


def test_executors_use_run_transitions_instead_of_direct_status_writes() -> None:
    root = Path(__file__).resolve().parents[1]
    actual = {}
    for path in sorted((root / "src/precis").rglob("*.py")):
        count = _status_call_count(path.read_text(encoding="utf-8"))
        if count:
            actual[path.relative_to(root).as_posix()] = count
    assert not actual, (
        f"Use precis.workers.run_state for worker-held run transitions. Direct status writes found in {actual}"
    )
