"""The pytest API plugins use for portable document and design tests."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

import precis.docstore as api
from precis.testing import design_documents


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
        "record": api.RecordStore,
    }
    assert isinstance(first, expected[backend])
    assert isinstance(second, expected[backend])
    first.write_json("a.json", {"first": True}, expect=None)
    assert first.read_json("a.json") == {"first": True}
    assert second.names() == []


class _Namespace:
    name = "design"

    def design_of(self, name: str) -> str | None:
        slug, slash, _ = name.partition("/")
        return slug if slash else None

    def describe(
        self, slug: str, read: Callable[[str], api.Document | None]
    ) -> api.Described | None:
        board = read(f"{slug}/board.json")
        return None if board is None else api.Described(board.json["title"], "", {})


@pytest.mark.parametrize("backend", ["memory", "directory"])
def test_the_plugin_helper_wraps_document_storage_with_numbered_memory_things(
    backend: str,
    tmp_path: Path,
) -> None:
    documents: api.DocumentStore = (
        api.MemoryStore() if backend == "memory" else api.DirectoryStore(tmp_path)
    )
    designs = design_documents(documents, _Namespace())
    assert isinstance(designs.things, api.MemoryThings)
    designs.write_json("board/board.json", {"title": "Board"}, expect=None)
    number = designs.thing("board")
    assert number is not None
    assert designs.slug_of(number) == "board"
    assert documents.read_json("board/board.json") == {"title": "Board"}
    designs.delete("board/board.json", expect=api.ANY)
    assert designs.thing("board") == number
    assert designs.slug_of(number) == "board"
