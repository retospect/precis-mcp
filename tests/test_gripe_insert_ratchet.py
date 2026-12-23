"""The copied host must never create a gripe through the old row writer.

Detect literal kind arguments to insert_ref. The former handler's own
exception is gone along with the handler. New gripes use the content door.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests import _shrink_only
from tests._policy_scan import read_text, walk_files

ROOT = Path(__file__).resolve().parent.parent


def count_gripe_inserts(source: str) -> int:
    """``insert_ref(..., kind="gripe", ...)`` calls in ``source``."""
    if "insert_ref" not in source:
        return 0
    n = 0
    for node in ast.walk(_shrink_only.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "insert_ref":
            continue
        n += sum(
            1
            for kw in node.keywords
            if kw.arg == "kind"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value == "gripe"
        )
    return n


def scan(root: Path = ROOT) -> dict[str, int]:
    """``{repo-relative file: gripe insert count}`` under ``src``."""
    out: dict[str, int] = {}
    for path in walk_files(root / "src", "*.py"):
        rel = path.relative_to(root).as_posix()
        n = count_gripe_inserts(read_text(path))
        if n:
            out[rel] = n
    return out


def test_count_sees_literal_gripe_kind_only() -> None:
    source = (
        "store.insert_ref(kind='gripe', title=t)\n"
        'insert_ref(\n    title=t,\n    kind="gripe",\n)\n'
        "store.insert_ref(kind='todo', title=t)\n"
        "store.insert_ref(kind=kind, title=t)\n"
        "# insert_ref(kind='gripe')\n"
    )
    assert count_gripe_inserts(source) == 2


def test_scan_covers_workers_and_handlers(tmp_path: Path) -> None:
    handlers = tmp_path / "src" / "precis" / "handlers"
    workers = tmp_path / "src" / "precis" / "workers"
    handlers.mkdir(parents=True)
    workers.mkdir(parents=True)
    call = "store.insert_ref(kind='gripe', title='x')\n"
    (handlers / "gripe.py").write_text(call, encoding="utf-8")
    (workers / "filer.py").write_text(call, encoding="utf-8")
    assert scan(tmp_path) == {
        "src/precis/handlers/gripe.py": 1,
        "src/precis/workers/filer.py": 1,
    }


def test_no_legacy_gripe_inserts() -> None:
    assert scan() == {}
