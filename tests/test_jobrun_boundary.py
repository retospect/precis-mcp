"""Enforce one portable jobrun unit with one SQL owner and explicit public names."""

from __future__ import annotations

import ast
import graphlib
import hashlib
from pathlib import Path

import pytest

import precis_jobrun as native
from precis import jobrun
from tests.test_jobrun_contract import MIGRATIONS, SIGNATURES

ROOT = Path(__file__).resolve().parents[1] / "src/precis/jobrun"
LIB = ROOT.parents[1] / "precis_jobrun"
MODULES = frozenset(
    {
        "__init__",
        "_facts",
        "_lifecycle",
        "_predicates",
        "_projection",
        "_queue",
        "_rows",
        "_sql",
        "_transitions",
        "_types",
        "lease",
        "owner_hold",
        "slots",
    }
)
LIBRARY_DEPS = frozenset(
    {
        "__future__",
        "collections.abc",
        "dataclasses",
        "datetime",
        "importlib.resources",
        "typing",
        "mcp_dispatch_pg",
        "psycopg",
        "psycopg.types.json",
    }
)
FORBIDDEN = frozenset(
    {
        "connect",
        "transaction",
        "commit",
        "rollback",
        "migrate",
        "apply_all",
        "entry_points",
        "import_module",
        "__import__",
        "getattr",
        "exec",
        "eval",
    }
)
HOST = {
    "Holder",
    "MODULE",
    "LIVE",
    "TERMINAL",
    "By",
    "Order",
    "Time",
    "ReadColumns",
    "ReadProjection",
    "nonnegative",
}
LIBRARY = {
    "Completion",
    "Output",
    "Wait",
    "Closure",
    "EventWrite",
    "InitialLease",
    "Restart",
    "Search",
    "Selection",
    "Submission",
    "Window",
    "reclaimable",
    "valid_claim",
    "set_deadline",
    "lease",
    "owner_hold",
    "slots",
}


def _local(node: ast.ImportFrom) -> set[str]:
    if node.level != 1:
        raise ValueError("outside unit")
    names = {node.module} if node.module else {a.name for a in node.names}
    if not names <= MODULES:
        raise ValueError("unowned import")
    return names


def _imports(source: str) -> set[str]:
    edges: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                edges.update(_local(node))
            elif node.module not in LIBRARY_DEPS:
                raise ValueError("external dependency")
            if node.module == "mcp_dispatch_pg" and any(
                a.name not in {"Holder", "Module"} for a in node.names
            ):
                raise ValueError("migration runner")
            if any(a.name in FORBIDDEN or a.name == "*" for a in node.names):
                raise ValueError("implicit dependency")
        elif isinstance(node, ast.Import):
            if any(a.name == "mcp_dispatch_pg" for a in node.names):
                raise ValueError("migration runner")
            if any(a.name not in LIBRARY_DEPS for a in node.names):
                raise ValueError("external dependency")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN:
            raise ValueError("side effect")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN:
            raise ValueError("indirect operation")
    return edges


def test_all_queue_sources_and_resources_have_exactly_one_owner() -> None:
    """The library owns its modules, pinned migrations and typing marker within 6000 lines."""
    owned = {LIB / f"{m}.py" for m in MODULES}
    sql = {LIB / "migrations" / name for name in MIGRATIONS}
    actual = {p for p in LIB.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    assert owned | sql | {LIB / "py.typed"} == actual
    assert (LIB / "py.typed").read_bytes() == b""
    assert {p for p in LIB.rglob("*") if p.is_symlink()} == set()
    assert set((LIB / "migrations").iterdir()) == sql
    assert not (ROOT / "migrations").exists()
    assert not (ROOT / "native").exists()
    assert all(
        hashlib.sha256(p.read_bytes()).hexdigest() == MIGRATIONS[p.name] for p in sql
    )
    assert sum(len(p.read_bytes().splitlines()) for p in actual) <= 6000
    assert native.MODULE is jobrun.MODULE


def test_connection_owned_library_has_no_host_or_policy_dependencies() -> None:
    """Every library module passes the import scan, forms no cycle and is reachable from __init__."""
    graph = {
        mod: _imports((LIB / (mod + ".py")).read_text(encoding="utf-8"))
        for mod in MODULES
    }
    assert set(graphlib.TopologicalSorter(graph).static_order()) == MODULES
    reachable = {"__init__"}
    for mod in reversed(tuple(graphlib.TopologicalSorter(graph).static_order())):
        if mod in reachable:
            reachable.update(graph[mod])
    assert reachable == MODULES


def test_public_operations_are_explicit_and_resolve_once() -> None:
    """Both export lists match the expected host and library names with no duplicate or private name."""
    host = HOST | {key for key in SIGNATURES if "." not in key}
    assert len(jobrun.__all__) == len(host)
    assert set(jobrun.__all__) == host
    expected = (host - {"identity"}) | LIBRARY
    assert len(native.__all__) == len(expected)
    assert set(native.__all__) == expected
    for name in native.__all__:
        assert not name.startswith("_")
        assert getattr(native, name) is not None


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("from precis.store import Store", "external dependency"),
        ("import precis.jobapi", "external dependency"),
        ("from .. import settings", "outside unit"),
        ("from ._unknown import fn", "unowned import"),
        ("from ._rows import *", "implicit dependency"),
        ("from importlib.metadata import entry_points", "external dependency"),
        ("plugins.entry_points()", "side effect"),
        ("from psycopg import connect as session", "implicit dependency"),
        ("from mcp_dispatch_pg import Runner as boot", "migration runner"),
        ("import mcp_dispatch_pg as pg", "migration runner"),
        ("conn.commit()", "side effect"),
        ("with conn.transaction(): pass", "side effect"),
        ("conn.rollback()", "side effect"),
        ("runner.migrate(url)", "side effect"),
        ("__import__('precis')", "indirect operation"),
        ("getattr(connection, 'commit')()", "indirect operation"),
        ("from importlib import import_module as load", "external dependency"),
        ("loader.import_module('precis')", "side effect"),
    ],
)
def test_library_boundary_refuses_implicit_dependencies_and_owned_transactions(
    source: str,
    reason: str,
) -> None:
    """The scan rejects outside imports, migration runners, star imports and transaction calls."""
    with pytest.raises(ValueError, match=f"^{reason}$"):
        _imports(source)


def test_portable_root_imports_before_any_application_package(tmp_path: Path) -> None:
    """Load this exact source root in a fresh process without importing any host root."""
    import subprocess
    import sys

    program = """
import sys
from pathlib import Path
src=Path(sys.argv[1])
sys.path.insert(0,str(src))
blocked=set(sys.argv[2:])
assert not blocked.intersection(sys.modules)
seen=[]
class NoHost:
    def find_spec(self,name,*args):
        if name.split(".")[0] in blocked:
            seen.append(name)
            raise ImportError(name)
sys.meta_path.insert(0,NoHost())
import precis_jobrun
assert Path(precis_jobrun.__file__).resolve().parent==src/"precis_jobrun"
assert not seen, seen
assert not blocked.intersection(sys.modules)
assert len(list(precis_jobrun.MODULE.directory.iterdir()))==13
assert not hasattr(precis_jobrun,"identity")
"""
    roots = sorted(
        p.name
        for p in LIB.parent.iterdir()
        if p.is_dir() and p != LIB and (p / "__init__.py").exists()
    )
    assert "precis" in roots
    subprocess.run(
        [sys.executable, "-IB", "-c", program, str(LIB.parent), *roots],
        cwd=tmp_path,
        check=True,
        timeout=15,
    )
