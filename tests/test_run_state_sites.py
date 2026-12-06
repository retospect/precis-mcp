"""Direct status writes have an exact per-file ceiling."""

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


_COUNTS = {
    "src/precis/workers/asks_triage.py": 1,
    "src/precis/workers/chase.py": 12,
    "src/precis/workers/executors/_common.py": 2,
    "src/precis/workers/executors/claude_docker.py": 6,
    "src/precis/workers/executors/claude_inproc.py": 22,
    "src/precis/workers/executors/coordinator.py": 5,
    "src/precis/workers/executors/devin_api.py": 4,
    "src/precis/workers/executors/job_inproc.py": 2,
    "src/precis/workers/executors/ssh_node.py": 5,
    "src/precis/workers/halt_policy.py": 1,
    "src/precis/workers/run_state.py": 3,
    "src/precis/workers/scheduler.py": 1,
    "src/precis/workers/wake_runner.py": 3,
}


def test_direct_status_write_counts_match_the_table() -> None:
    root = Path(__file__).resolve().parents[1]
    actual = {}
    for path in sorted((root / "src/precis").rglob("*.py")):
        count = _status_call_count(path.read_text(encoding="utf-8"))
        if count:
            actual[path.relative_to(root).as_posix()] = count
    mismatches = []
    for name in sorted(actual.keys() | _COUNTS.keys()):
        found, allowed = actual.get(name, 0), _COUNTS.get(name, 0)
        if found > allowed:
            mismatches.append(f"{name}: count {found} exceeds table {allowed}")
        elif found < allowed:
            mismatches.append(
                f"{name}: count {found} is below table {allowed}; lower the table"
            )
    assert not mismatches, (
        "\n".join(mismatches)
        + "\nCall precis.workers.run_state for worker-held run transitions."
    )
