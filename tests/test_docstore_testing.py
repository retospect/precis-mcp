"""The pytest API plugins use for portable document tests."""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType

import mcp_dispatch_store as api
import pytest

from precis.docstore import RecordStore


def test_the_plugin_fixture_supplies_the_public_api_and_independent_empty_stores(
    document_store: tuple[Callable[[], api.DocumentStore], ModuleType],
    request: pytest.FixtureRequest,
) -> None:
    make, public_api = document_store
    assert public_api is api
    first, second = make(), make()
    assert first.names() == second.names() == []
    backend = request.node.callspec.params["document_store"]
    expected = {
        "memory": api.MemoryStore,
        "directory": api.DirectoryStore,
        "record": RecordStore,
    }
    assert isinstance(first, expected[backend])
    assert isinstance(second, expected[backend])
    first.write_json("a.json", {"first": True}, expect=None)
    assert first.read_json("a.json") == {"first": True}
    assert second.names() == []
