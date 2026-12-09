"""precis.content.types re-exports every core type and exception, not storage.

Gate-grant design §4 (gr8888533, fence prep gr8888542): the module is where
callers outside the storage owners will take their ``mcp_dispatch_pg`` names
from once the protected contract lands, so it must carry every value type and
exception, as the very same objects, and nothing that reaches the database
(``Content``, ``Pool``, ``Call``, ``Runner``).
"""

from __future__ import annotations

import ast
import dataclasses
import re
from pathlib import Path

import mcp_dispatch_pg
import pytest
from mcp_dispatch_pg.attention import Attention
from mcp_dispatch_pg.content._types import Cursor
from mcp_dispatch_pg.record import JSON, Data
from mcp_dispatch_pg.work import Work

from precis.content import types

ROOT = Path(__file__).resolve().parents[1]
#: Objects that reach the database (storage, a pool, a live connection, the
#: migration machinery): imported only by the storage owners.
NOT_TYPES = frozenset({"Content", "Pool", "Call", "Runner"})
#: What a database-access object has: a method that opens or runs SQL, a
#: storage verb, or a field holding a connection, a pool or storage.
_DB_METHODS = frozenset(
    {
        "connection",
        "cursor",
        "execute",
        "transaction",
        "own",
        "migrate",
        "close",
        "put",
        "retire",
        "lock",
    }
)
_DB_FIELD = re.compile(
    r"\b(?:Connection|AsyncConnection|Pool|ConnectionPool|Content)\b"
)


def _reaches_the_database(value: object) -> bool:
    """Structural, not a name list: a new DB object upstream is caught too."""
    if not isinstance(value, type):
        return False
    if any(callable(getattr(value, name, None)) for name in _DB_METHODS):
        return True
    if dataclasses.is_dataclass(value):
        return any(
            _DB_FIELD.search(str(field.type)) for field in dataclasses.fields(value)
        )
    return bool(
        _DB_FIELD.search(
            " ".join(map(str, getattr(value, "__annotations__", {}).values()))
        )
    )


@pytest.mark.parametrize("name", sorted(NOT_TYPES))
def test_the_detector_knows_each_database_object(name: str) -> None:
    assert _reaches_the_database(getattr(mcp_dispatch_pg, name)), name


@pytest.mark.parametrize("name", sorted(types.__all__))
def test_no_export_reaches_the_database(name: str) -> None:
    assert not _reaches_the_database(getattr(types, name)), name


@pytest.mark.parametrize("name", sorted(set(mcp_dispatch_pg.__all__) - NOT_TYPES))
def test_every_public_type_is_the_same_object(name: str) -> None:
    assert getattr(types, name) is getattr(mcp_dispatch_pg, name)


def test_the_submodule_types_are_the_same_objects() -> None:
    assert types.JSON is JSON
    assert types.Data is Data
    assert types.Work is Work
    assert types.Attention is Attention
    assert types.Cursor is Cursor


def test_storage_is_not_re_exported() -> None:
    for name in NOT_TYPES:
        assert not hasattr(types, name), name
        assert name not in types.__all__


def test_all_names_exactly_what_the_module_carries() -> None:
    public = {name for name in vars(types) if not name.startswith("_")}
    assert set(types.__all__) == public - {"annotations"}


def _imported_capitalised_names() -> set[str]:
    """Every capitalised name src/ imports from mcp_dispatch_pg (types,
    exceptions, constants); functions and modules are lower case."""
    names: set[str] = set()
    for path in (ROOT / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.split(".")[0] == "mcp_dispatch_pg"
            ):
                names.update(
                    alias.name for alias in node.names if alias.name[:1].isupper()
                )
    return names


def test_every_type_src_imports_today_is_carried() -> None:
    """A caller moving off the raw package finds each name it uses here."""
    missing = _imported_capitalised_names() - NOT_TYPES - set(types.__all__)
    assert not missing, sorted(missing)
