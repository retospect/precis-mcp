"""The portable document contract and copying between its implementations."""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any

import pytest

import precis.docstore as api
from tests.docstore_contract import check_store


def test_the_contract_is_the_unchanged_shared_file() -> None:
    source = Path(__file__).with_name("docstore_contract.py").read_bytes()
    assert hashlib.sha256(source).hexdigest() == (
        "156682f82b1af7a88d56f3eb81156e08816916313a187343bc9a1960931525ff"
    )


def test_the_memory_store_obeys_the_complete_document_contract() -> None:
    check_store(api.MemoryStore, api)


def test_the_directory_store_obeys_the_complete_document_contract(
    tmp_path: Path,
) -> None:
    def make() -> api.DirectoryStore:
        return api.DirectoryStore(tmp_path / uuid.uuid4().hex, create=True)

    check_store(make, api)


def test_copying_writes_the_selected_documents_in_one_unit_and_keeps_other_documents() -> (
    None
):
    class ObservedStore(api.MemoryStore):
        def __init__(self) -> None:
            super().__init__()
            self.units: list[list[Any]] = []

        def apply(self, changes: Any) -> dict[str, str | None]:
            unit = list(changes)
            self.units.append(unit)
            return super().apply(unit)

    source, target = api.MemoryStore(), ObservedStore()
    source.write_json("selected/board.json", {"title": "Board"}, expect=None)
    source.write_bytes("selected/output.bin", b"\x00\xff", expect=None)
    source.write_json("selected/null.json", None, expect=None)
    source.write_json("other/board.json", "not selected", expect=None)
    target.write_json("selected/extra.json", "keep", expect=None)
    target.units.clear()

    names = api.copy_documents(source, target, "selected/", expect=None)

    assert names == ["selected/board.json", "selected/null.json", "selected/output.bin"]
    assert len(target.units) == 1
    assert [change.name for change in target.units[0]] == names
    assert all(change.expect is None for change in target.units[0])
    assert target.names() == sorted([*names, "selected/extra.json"])
    for name in names:
        assert target.read(name) == source.read(name)
    assert target.read_json("selected/extra.json") == "keep"


def test_copying_for_a_first_load_conflicts_without_copying_any_document() -> None:
    source, target = api.MemoryStore(), api.MemoryStore()
    source.write_json("a.json", "new", expect=None)
    source.write_json("z.json", "new", expect=None)
    revision = target.write_json("z.json", "old", expect=None)

    with pytest.raises(api.RevisionConflict):
        api.copy_documents(source, target, expect=None)

    assert target.names() == ["z.json"]
    assert target.revision("z.json") == revision
    assert target.read_json("z.json") == "old"


def test_copying_with_any_overwrites_existing_documents() -> None:
    source, target = api.MemoryStore(), api.MemoryStore()
    source.write_json("a.json", {"new": True}, expect=None)
    target.write_json("a.json", {"old": True}, expect=None)
    target.write_bytes("extra.txt", b"keep", expect=None)

    assert api.copy_documents(source, target, expect=api.ANY) == ["a.json"]
    assert target.read_json("a.json") == {"new": True}
    assert target.read_bytes("extra.txt") == b"keep"


def test_an_empty_copy_writes_no_names() -> None:
    assert api.copy_documents(api.MemoryStore(), api.MemoryStore(), expect=None) == []
