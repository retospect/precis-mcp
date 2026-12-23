"""The native execution unit must load on its own and tolerate no host edges."""

from __future__ import annotations

import ast
import graphlib
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import precis_jobrun
from precis.workers import claim_budget, claim_holds
from precis_worker import budget, grants, holds

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src/precis_worker"
OWNED = {
    "__init__",
    "budget",
    "order",
    "holds",
    "grants",
    "settlement",
    "windows",
    "claims",
    "reserve",
}
DEPS = {
    "__future__",
    "collections.abc",
    "math",
    "datetime",
    "dataclasses",
    "typing",
    "precis_jobrun",
    "psycopg",
}


def _edges(text: str) -> set[str]:
    edges = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            if any(a.name not in DEPS for a in node.names):
                raise ValueError("outside dependency")
        elif isinstance(node, ast.ImportFrom):
            if any(a.name == "*" for a in node.names):
                raise ValueError("star import")
            if node.level:
                local = {node.module} if node.module else {a.name for a in node.names}
                if node.level != 1 or not local <= OWNED:
                    raise ValueError("unowned import")
                edges.update(local)
            elif node.module not in DEPS:
                raise ValueError("outside dependency")
            elif node.module == "precis_jobrun":
                if any(a.name not in precis_jobrun.__all__ for a in node.names):
                    raise ValueError("private queue import")
        elif isinstance(node, (ast.Attribute, ast.Name)):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if name in {"exec", "eval", "import_module", "__import__"}:
                raise ValueError("dynamic dependency")
    return edges


def test_checked_worker_has_an_explicit_package_and_source_inventory():
    """The worker has only owned modules and an empty typing marker with no import cycles."""
    tool = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    assert "src/precis_worker" in tool["hatch"]["build"]["targets"]["wheel"]["packages"]
    assert "precis_worker" in tool["importlinter"]["root_packages"]
    files = {
        path
        for path in PACKAGE.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    assert not any(path.is_symlink() for path in PACKAGE.rglob("*"))
    sources = {PACKAGE / f"{module}.py" for module in OWNED}
    assert files == sources | {PACKAGE / "py.typed"}
    assert (PACKAGE / "py.typed").read_bytes() == b""
    graph = {path.stem: _edges(path.read_text(encoding="utf-8")) for path in sources}
    assert set(graphlib.TopologicalSorter(graph).static_order()) == OWNED


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("from precis.workers import heartbeat", "outside dependency"),
        ("import precis.jobrun as library", "outside dependency"),
        ("from precis_jobrun import _sql", "private queue import"),
        ("from precis_jobrun._sql import _grant", "outside dependency"),
        ("from precis_jobrun import *", "star import"),
        ("from .. import budget", "unowned import"),
        ("from .unknown import reader", "unowned import"),
        ("def later():\n    import mcp_dispatch", "outside dependency"),
        ("__import__('precis')", "dynamic dependency"),
    ],
)
def test_dependency_guard_rejects_an_accidental_application_edge(code, reason):
    """The import scan raises for host, private, star, unowned, deferred and dynamic imports."""
    with pytest.raises(ValueError, match=reason):
        _edges(code)


def test_one_budget_implementation():
    """The application budget helpers are the same objects as the worker budget functions."""
    for name in ("declared", "available", "valid_inputs", "maximum"):
        assert getattr(claim_budget, name) is getattr(budget, name)


def test_one_physical_grant_implementation():
    """The application and worker share the same grant and hold functions."""
    for name in [
        "authorized",
        "current",
        "intact",
        "renew",
        "take_renewable",
        "takeover",
        "valid_grant",
    ]:
        assert getattr(claim_holds, name) is getattr(grants, name)
    for name in ["attach", "readable", "refund", "unreadable", "verified"]:
        assert getattr(claim_holds, name) is getattr(holds, name)


def test_import_worker_with_application_blocked(tmp_path: Path):
    """Every worker module imports in a clean process with the application blocked."""
    probe = """
from importlib import import_module
from pathlib import Path
import sys
src = Path(sys.argv[1])
sys.path.insert(0, str(src))
blocked = {p.name for p in src.iterdir() if (p / "__init__.py").is_file()}
blocked -= {"precis_worker", "precis_jobrun"}
blocked |= {"mcp_dispatch", "mcp_dispatch_jobs"}
assert "precis" in blocked
seen = []
class NoHost:
    def find_spec(self, name, *args):
        if name.split(".")[0] in blocked:
            seen.append(name)
            raise ImportError(name)
sys.meta_path.insert(0, NoHost())
for module in sys.argv[2:]:
    mod = import_module("precis_worker" + ("" if module == "__init__" else "." + module))
    assert Path(mod.__file__).resolve().parent == src / "precis_worker"
assert not seen, seen
assert not blocked.intersection(sys.modules)
"""
    subprocess.run(
        [sys.executable, "-IB", "-c", probe, str(PACKAGE.parent), *sorted(OWNED)],
        check=True,
        timeout=15,
        cwd=tmp_path,
    )
