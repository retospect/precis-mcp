"""A design's record follows its documents, including a failed unit."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

import precis.docstore as api


class _Namespace:
    name = "design"

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.reads: dict[str, api.Document | None] = {}
        self.fail: str | None = None

    def design_of(self, name: str) -> str | None:
        slug, slash, _ = name.partition("/")
        return slug if slash else None

    def describe(
        self, slug: str, read: Callable[[str], api.Document | None]
    ) -> api.Described | None:
        self.calls.append(slug)
        if self.fail == slug:
            raise RuntimeError("Describe failed; repair the design before retrying")
        board = read(f"{slug}/board.json")
        self.reads[slug] = board
        if board is None:
            return None
        notes = read(f"{slug}/notes.txt")
        return api.Described(
            board.json["title"],
            "" if notes is None else (notes.data or b"").decode("utf-8"),
            {"plugin": True},
            board.json.get("identity"),
        )


class _ObservedThings(api.MemoryThings):
    def __init__(self) -> None:
        super().__init__()
        self.kept: list[tuple[str, api.Described]] = []
        self.dropped: list[str] = []

    def keep(self, slug: str, described: api.Described) -> int:
        self.kept.append((slug, described))
        return super().keep(slug, described)

    def drop(self, slug: str) -> None:
        self.dropped.append(slug)
        super().drop(slug)


def _designs() -> tuple[
    api.DesignDocuments, api.MemoryStore, _Namespace, _ObservedThings
]:
    documents, namespace, things = api.MemoryStore(), _Namespace(), _ObservedThings()
    return (
        api.DesignDocuments(documents, namespace, things),
        documents,
        namespace,
        things,
    )


def test_a_design_described_after_two_writes_gets_one_number_and_the_final_state() -> (
    None
):
    designs, documents, namespace, things = _designs()

    made = designs.apply(
        [
            api.Write("board/board.json", {"title": "Board"}, expect=None),
            api.Write("board/notes.txt", b"both changes are visible", expect=None),
        ]
    )

    number = designs.thing("board")
    assert number is not None
    assert designs.slug_of(number) == "board"
    assert namespace.calls == ["board"]
    assert things.kept == [
        ("board", api.Described("Board", "both changes are visible", {"plugin": True}))
    ]
    assert made == {name: documents.revision(name) for name in documents.names()}


@pytest.mark.parametrize("identity", [None, "one"])
def test_describing_the_same_design_again_keeps_its_number(
    identity: str | None,
) -> None:
    designs, _, _, things = _designs()
    designs.write_json(
        "board/board.json", {"title": "First", "identity": identity}, expect=None
    )
    number = designs.thing("board")

    designs.write_json(
        "board/board.json", {"title": "Second", "identity": identity}, expect=api.ANY
    )

    assert designs.thing("board") == number
    assert things.kept[-1][1].title == "Second"


@pytest.mark.parametrize("identity", ["", "one"])
def test_a_missing_description_retires_the_thing_and_a_matching_identity_revives_it(
    identity: str | None,
) -> None:
    designs, _, namespace, things = _designs()
    board = {"title": "Board", "identity": identity}
    designs.write_json("board/board.json", board, expect=None)
    number = designs.thing("board")
    assert number is not None

    designs.delete("board/board.json", expect=api.ANY)

    assert namespace.reads["board"] is None
    assert things.dropped == ["board"]
    assert designs.thing("board") == number
    assert designs.slug_of(number) == "board"
    designs.write_json("board/board.json", board, expect=None)
    assert designs.thing("board") == number
    assert designs.slug_of(number) == "board"


@pytest.mark.parametrize(
    "identities", [(None, None), ("old", "new"), (None, "new"), ("old", None)]
)
def test_a_retired_memory_thing_without_a_matching_identity_keeps_only_its_old_state(
    identities: tuple[str | None, str | None],
) -> None:
    things = api.MemoryThings()
    old_identity, new_identity = identities
    described = api.Described("Old", "Old body", {"old_only": True}, old_identity)
    old = things.keep("board", described)
    things.drop("board")
    assert things.thing("board") == old
    assert things.slug_of(old) == "board"

    fresh = api.Described("New", "New body", {}, new_identity)
    new = things.keep("board", fresh)

    assert new != old
    assert things.thing("board") == new
    assert things.slug_of(new) == "board"
    assert things.slug_of(old) is None
    assert things._things[old] == (described, True)
    assert things._things[new] == (fresh, False)


def test_putting_a_removed_design_without_identity_makes_a_new_memory_thing() -> None:
    designs, _, _, things = _designs()
    designs.write_json("board/board.json", {"title": "Old"}, expect=None)
    old = designs.thing("board")
    assert old is not None
    designs.delete("board/board.json", expect=api.ANY)

    designs.write_json("board/board.json", {"title": "New"}, expect=None)

    new = designs.thing("board")
    assert new is not None and new != old
    assert designs.slug_of(new) == "board"
    assert designs.slug_of(old) is None
    assert things._things[old][1] is True


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("identities", [("old", "new"), (None, "new"), ("old", None)])
def test_another_identity_gets_a_new_number_and_the_old_number_loses_the_slug(
    retired: bool, identities: tuple[str | None, str | None]
) -> None:
    designs, _, _, _ = _designs()
    old_identity, new_identity = identities
    designs.write_json(
        "board/board.json", {"title": "Old", "identity": old_identity}, expect=None
    )
    old = designs.thing("board")
    assert old is not None
    if retired:
        designs.delete("board/board.json", expect=api.ANY)

    designs.write_json(
        "board/board.json", {"title": "New", "identity": new_identity}, expect=api.ANY
    )

    new = designs.thing("board")
    assert new is not None and new != old
    assert designs.slug_of(new) == "board"
    assert designs.slug_of(old) is None


def test_a_failing_description_leaves_every_document_and_thing_unchanged() -> None:
    designs, documents, namespace, things = _designs()
    designs.write_json("a/board.json", {"title": "Before"}, expect=None)
    number = designs.thing("a")
    before = documents.read("a/board.json")
    versions = documents.versions("a/board.json")
    namespace.fail = "z"

    with pytest.raises(RuntimeError, match="Describe failed"):
        designs.apply(
            [
                api.Write(
                    "a/board.json",
                    {"title": "Changed", "identity": "new"},
                    expect=api.ANY,
                ),
                api.Write("z/board.json", {"title": "Fails"}, expect=None),
            ]
        )

    assert documents.names() == ["a/board.json"]
    assert documents.read("a/board.json") == before
    assert documents.versions("a/board.json") == versions
    assert things.thing("a") == number
    assert things.thing("z") is None
    namespace.fail = None
    designs.write_json("next/board.json", {"title": "Next"}, expect=None)
    assert number is not None and designs.thing("next") == number + 1


def test_a_failing_keeper_rolls_back_the_documents_and_previous_keeper_changes() -> (
    None
):
    class FailingThings(api.MemoryThings):
        def keep(self, slug: str, described: api.Described) -> int:
            number = super().keep(slug, described)
            if slug == "z":
                raise RuntimeError("Keep failed; repair the keeper before retrying")
            return number

    documents, things = api.MemoryStore(), FailingThings()
    designs = api.DesignDocuments(documents, _Namespace(), things)
    with pytest.raises(RuntimeError, match="Keep failed"):
        designs.apply(
            [
                api.Write("a/board.json", {"title": "First"}, expect=None),
                api.Write("z/board.json", {"title": "Fails"}, expect=None),
            ]
        )
    assert documents.names() == []
    assert things.thing("a") is None
    assert things.thing("z") is None
    assert things.keep("later", api.Described("Later", "", {})) == 1


def test_a_directory_design_is_written_and_a_failing_description_leaves_its_files_unchanged(
    tmp_path: Path,
) -> None:
    documents, namespace, things = (
        api.DirectoryStore(tmp_path),
        _Namespace(),
        api.MemoryThings(),
    )
    designs = api.DesignDocuments(documents, namespace, things)
    designs.write_json("board/board.json", {"title": "Before"}, expect=None)
    number = designs.thing("board")
    before = documents.read("board/board.json")
    bytes_before = (tmp_path / "board" / "board.json").read_bytes()
    namespace.fail = "board"

    with pytest.raises(RuntimeError, match="Describe failed"):
        designs.write_json("board/board.json", {"title": "Changed"}, expect=api.ANY)

    assert designs.atomic is False
    assert designs.history is False
    assert documents.read("board/board.json") == before
    assert (tmp_path / "board" / "board.json").read_bytes() == bytes_before
    assert designs.thing("board") == number


def test_documents_of_no_design_do_not_make_a_thing_or_request_a_description() -> None:
    designs, documents, namespace, things = _designs()
    revision = designs.write_json("catalog.json", [1], expect=None)
    assert designs.read("catalog.json") == documents.read("catalog.json")
    assert designs.read_json("catalog.json") == [1]
    assert designs.revision("catalog.json") == revision
    assert designs.names("cat") == ["catalog.json"]
    assert designs.versions("catalog.json") == documents.versions("catalog.json")
    assert namespace.calls == []
    assert things.kept == []
    assert things.dropped == []


def test_the_design_wrapper_restores_and_reads_bytes_through_its_underlying_store() -> (
    None
):
    designs, documents, _, _ = _designs()
    revision = designs.write_bytes("catalog.txt", b"one", expect=None)
    designs.write_bytes("catalog.txt", b"two", expect=revision)
    assert designs.read_bytes("catalog.txt") == b"two"
    assert designs.read("catalog.txt", revision).data == b"one"
    assert designs.restore("catalog.txt", revision, expect=api.ANY) == revision
    assert designs.read_bytes("catalog.txt") == b"one"
    assert documents.read_bytes("catalog.txt") == b"one"


def test_an_empty_unit_does_not_describe_any_design() -> None:
    designs, _, namespace, things = _designs()
    assert designs.apply([]) == {}
    assert namespace.calls == []
    assert things.kept == []
