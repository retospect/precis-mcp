"""Document and design records in a disposable, independently migrated core DB."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg.file import file_id
from mcp_dispatch_pg.link import link_put
from mcp_dispatch_pg.tag import tag, tag_id
from psycopg import sql
from psycopg.conninfo import make_conninfo

import precis.docstore as api
from precis.testing import docstore as _fixtures
from tests.docstore_contract import check_store

core_connection = _fixtures.docstore_connection


def _record(connection: psycopg.Connection[Any], number: int) -> dict[str, Any]:
    row = connection.execute(
        "SELECT to_jsonb(r) FROM core.record AS r WHERE id = %s", (number,)
    ).fetchone()
    assert row is not None
    return row[0]


def _snapshot(connection: psycopg.Connection[Any]) -> list[list[tuple[Any, ...]]]:
    return [
        connection.execute(
            sql.SQL(
                "SELECT to_jsonb(r) FROM core.{} AS r ORDER BY to_jsonb(r)::text"
            ).format(sql.Identifier(table))
        ).fetchall()
        for table in ("record", "alias", "blob", "event", "work")
    ]


class _Namespace:
    name = "design"

    def __init__(self) -> None:
        self.described: list[str] = []
        self.fail = False

    def design_of(self, name: str) -> str | None:
        slug, slash, _ = name.partition("/")
        return slug if slash else None

    def describe(
        self, slug: str, read: Callable[[str], api.Document | None]
    ) -> api.Described | None:
        self.described.append(slug)
        if self.fail:
            raise RuntimeError("Describe failed; repair the design before retrying")
        board = read(f"{slug}/board.json")
        if board is None:
            return None
        return api.Described(
            board.json["title"],
            "A design",
            {"plugin": True},
            board.json.get("identity"),
        )


def _designs(
    connection: psycopg.Connection[Any],
) -> tuple[api.DesignDocuments, api.RecordStore, api.RecordThings, _Namespace]:
    documents = api.RecordStore(connection, prefix="design", actor="writer")
    things = api.RecordThings(connection, type="design", actor="writer")
    namespace = _Namespace()
    return (
        api.DesignDocuments(documents, namespace, things),
        documents,
        things,
        namespace,
    )


def test_the_record_store_obeys_the_complete_document_contract(
    core_connection: psycopg.Connection[Any],
) -> None:
    def make() -> api.RecordStore:
        return api.RecordStore(
            core_connection, prefix="contract/" + uuid.uuid4().hex, actor="writer"
        )

    check_store(make, api)


def test_three_changes_have_one_statement_time(
    core_connection: psycopg.Connection[Any],
) -> None:
    documents = api.RecordStore(core_connection, prefix="design", actor="writer")
    documents.apply(
        [api.Write(f"board/{name}.json", name, expect=None) for name in ("a", "b", "c")]
    )
    states = [documents.versions(name)[0] for name in documents.names()]
    assert len({state.at for state in states}) == 1
    assert {state.by for state in states} == {"writer"}


def test_a_conflict_rolls_back_every_file_and_blob_of_the_unit(
    core_connection: psycopg.Connection[Any],
) -> None:
    documents = api.RecordStore(core_connection, prefix="design", actor="writer")
    revision = documents.write_json("b.json", "before", expect=None)
    before = _snapshot(core_connection)
    with pytest.raises(api.RevisionConflict) as raised:
        documents.apply(
            [
                api.Write("a.json", "new first", expect=None),
                api.Write("b.json", "new second", expect=None),
                api.Write("c.json", "new third", expect=None),
            ]
        )
    assert raised.value.name == "b.json"
    assert raised.value.expected is None
    assert raised.value.found == revision
    assert _snapshot(core_connection) == before


@pytest.mark.parametrize("idle", [False, True])
def test_rolling_back_the_callers_transaction_removes_the_store_write(
    core_connection: psycopg.Connection[Any], idle: bool
) -> None:
    if idle:
        core_connection.rollback()
    documents = api.RecordStore(core_connection, prefix="design", actor="writer")
    documents.write_json("a.json", {"temporary": True}, expect=None)
    core_connection.rollback()
    assert documents.names() == []
    assert core_connection.execute("SELECT count(*) FROM core.blob").fetchone() == (0,)


def test_the_store_leaves_autocommit_connections_uncommitted(
    core_connection: psycopg.Connection[Any],
) -> None:
    core_connection.rollback()
    core_connection.autocommit = True
    try:
        documents = api.RecordStore(core_connection, prefix="design", actor="writer")
        documents.write_json("a.json", "temporary", expect=None)
        core_connection.rollback()
        assert documents.names() == []
    finally:
        core_connection.rollback()
        core_connection.autocommit = False


def test_two_prefixes_do_not_see_each_others_names(
    core_connection: psycopg.Connection[Any],
) -> None:
    one = api.RecordStore(core_connection, prefix="one", actor="writer")
    two = api.RecordStore(core_connection, prefix="one-more", actor="writer")
    one.write_json("same.json", 1, expect=None)
    two.write_json("same.json", 2, expect=None)
    assert one.names() == two.names() == ["same.json"]
    assert one.read_json("same.json") == 1
    assert two.read_json("same.json") == 2
    assert one.names("same") == ["same.json"]
    assert two.names("missing") == []


def test_versions_name_the_actor_who_wrote_each_state(
    core_connection: psycopg.Connection[Any],
) -> None:
    writer = api.RecordStore(core_connection, prefix="design", actor="writer")
    editor = api.RecordStore(core_connection, prefix="design", actor="editor")
    writer.write_json("a.json", 1, expect=None)
    editor.write_json("a.json", 2, expect=api.ANY)
    editor.delete("a.json", expect=api.ANY)
    assert [version.by for version in writer.versions("a.json")] == [
        "editor",
        "editor",
        "writer",
    ]


def test_the_root_callback_is_asked_once_per_changed_name_in_change_order(
    core_connection: psycopg.Connection[Any],
) -> None:
    things = api.RecordThings(core_connection, type="design", actor="writer")
    things.keep("board", api.Described("Board", "Body", {}))
    number = things.thing("board")
    assert number is not None
    asked: list[str] = []

    def root(name: str) -> int:
        asked.append(name)
        return number

    documents = api.RecordStore(
        core_connection, prefix="design", actor="writer", root_of=root
    )
    documents.apply(
        [
            api.Write("board/b.json", 2, expect=None),
            api.Write("board/a.json", 1, expect=None),
        ]
    )
    assert asked == ["board/b.json", "board/a.json"]
    for name in documents.names():
        file = file_id(core_connection, name="design/" + name)
        assert file is not None
        assert _record(core_connection, file)["root"] == number


@pytest.mark.parametrize("identity", [None, "one"])
def test_a_described_record_is_created_and_edited_with_its_identity(
    core_connection: psycopg.Connection[Any], identity: str | None
) -> None:
    things = api.RecordThings(core_connection, type="design", actor="writer")
    assert things.thing("board") is None
    things.keep("board", api.Described("First", "First body", {"plugin": 1}, identity))
    number = things.thing("board")
    assert number is not None
    assert things.slug_of(number) == "board"
    assert _record(core_connection, number)["type"] == "design"
    things.keep(
        "board", api.Described("Second", "Second body", {"plugin": 2}, identity)
    )
    assert things.thing("board") == number
    row = _record(core_connection, number)
    assert row["title"] == "Second"
    assert row["text"] == "Second body"
    assert row["data"]["plugin"] == 2
    assert row["retired_at"] is None
    assert core_connection.execute(
        "SELECT record FROM core.alias WHERE scheme = 'design.design' AND value = 'board'"
    ).fetchone() == (number,)


@pytest.mark.parametrize("identity", ["", "one"])
def test_dropping_keeps_the_number_and_the_same_identity_revives_it(
    core_connection: psycopg.Connection[Any], identity: str | None
) -> None:
    things = api.RecordThings(core_connection, type="design", actor="writer")
    described = api.Described("Board", "Body", {}, identity)
    things.keep("board", described)
    number = things.thing("board")
    assert number is not None
    things.drop("board")
    assert _record(core_connection, number)["retired_at"] is not None
    assert things.thing("board") == number
    assert things.slug_of(number) == "board"
    things.drop("board")
    things.keep("board", described)
    assert things.thing("board") == number
    assert _record(core_connection, number)["retired_at"] is None
    things.drop("unknown")
    assert things.thing("unknown") is None
    assert things.slug_of(-1) is None


@pytest.mark.parametrize(
    "identities", [(None, None), ("old", "new"), (None, "new"), ("old", None)]
)
def test_a_retired_record_keeps_its_annotations_and_archive_when_its_slug_is_reused(
    core_connection: psycopg.Connection[Any],
    identities: tuple[str | None, str | None],
) -> None:
    things = api.RecordThings(core_connection, type="design", actor="writer")
    old_identity, new_identity = identities
    old = things.keep("board", api.Described("First", "First body", {}, old_identity))
    things.keep(
        "board", api.Described("Old", "Old body", {"old_only": True}, old_identity)
    )
    # The scratch database holds core only; tags need their type registered.
    core_connection.execute(
        "INSERT INTO core.type (slug, code, module, history) "
        "VALUES ('tag', 'tg', 'docstore-test', false)"
    )
    annotation = tag_id(core_connection, name="project:old", actor="writer")
    tag(core_connection, records=[old], tag=annotation, actor="writer")
    target = things.keep("other", api.Described("Other", "", {}))
    core_connection.execute(
        "INSERT INTO core.link_type (slug) VALUES ('docstore-test')"
    )
    link_put(core_connection, src=old, type="docstore-test", dst=target, actor="writer")
    things.drop("board")
    before = _record(core_connection, old)
    archive = core_connection.execute(
        "SELECT to_jsonb(r) FROM core.record AS r WHERE version AND replaced_by = %s ORDER BY id",
        (old,),
    ).fetchall()
    assert archive
    annotations = [
        core_connection.execute(query, (old,)).fetchall()
        for query in (
            "SELECT to_jsonb(t) FROM core.tagging AS t WHERE record = %s",
            "SELECT to_jsonb(l) FROM core.link AS l WHERE src = %s",
        )
    ]
    assert all(annotations)

    new = things.keep("board", api.Described("New", "New body", {}, new_identity))

    assert new != old
    assert things.thing("board") == new
    assert things.slug_of(new) == "board"
    assert things.slug_of(old) is None
    assert before["retired_at"] is not None
    assert _record(core_connection, old) == before
    assert (
        core_connection.execute(
            "SELECT to_jsonb(r) FROM core.record AS r WHERE version AND replaced_by = %s ORDER BY id",
            (old,),
        ).fetchall()
        == archive
    )
    for query, expected in zip(
        (
            "SELECT to_jsonb(t) FROM core.tagging AS t WHERE record = %s",
            "SELECT to_jsonb(l) FROM core.link AS l WHERE src = %s",
        ),
        annotations,
        strict=True,
    ):
        assert core_connection.execute(query, (old,)).fetchall() == expected
        assert core_connection.execute(query, (new,)).fetchall() == []
    row = _record(core_connection, new)
    assert row["retired_at"] is None
    assert row["data"] == {"_docstore": {"identity": new_identity}}


@pytest.mark.parametrize("identity", [None, "one"])
def test_a_put_does_not_revive_a_retired_placeholder(
    core_connection: psycopg.Connection[Any], identity: str | None
) -> None:
    things = api.RecordThings(core_connection, type="design", actor="writer")
    old = things._reserve("board")
    things.drop("board")
    before = _record(core_connection, old)

    new = things.keep("board", api.Described("Board", "", {}, identity))

    assert new != old
    assert things.thing("board") == new
    assert things.slug_of(old) is None
    assert _record(core_connection, old) == before
    assert _record(core_connection, new)["retired_at"] is None


@pytest.mark.parametrize("placeholder", [False, True])
def test_reserving_a_retired_slug_without_identity_moves_its_name_to_a_new_placeholder(
    core_connection: psycopg.Connection[Any], placeholder: bool
) -> None:
    things = api.RecordThings(core_connection, type="design", actor="writer")
    old = (
        things._reserve("board")
        if placeholder
        else things.keep("board", api.Described("Old", "", {}))
    )
    things.drop("board")
    before = _record(core_connection, old)

    new = things._reserve("board")

    assert new != old
    assert things.thing("board") == new
    assert things.slug_of(old) is None
    assert things.slug_of(new) == "board"
    assert _record(core_connection, old) == before
    row = _record(core_connection, new)
    assert row["retired_at"] is None
    assert row["data"] == {"_docstore": {"identity": None, "placeholder": True}}
    assert things._reserve("board") == new
    assert things.keep("board", api.Described("Board", "", {}, "one")) == new


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("identities", [("old", "new"), (None, "new"), ("old", None)])
def test_another_identity_moves_the_alias_and_retires_the_previous_thing(
    core_connection: psycopg.Connection[Any],
    retired: bool,
    identities: tuple[str | None, str | None],
) -> None:
    things = api.RecordThings(core_connection, type="design", actor="writer")
    old_identity, new_identity = identities
    things.keep("board", api.Described("Old", "Body", {}, old_identity))
    old = things.thing("board")
    assert old is not None
    if retired:
        things.drop("board")
    things.keep("board", api.Described("New", "Body", {}, new_identity))
    new = things.thing("board")
    assert new is not None and new != old
    assert things.slug_of(new) == "board"
    assert things.slug_of(old) is None
    assert _record(core_connection, old)["retired_at"] is not None
    assert _record(core_connection, new)["retired_at"] is None


def test_design_files_are_rows_under_the_thing_that_holds_the_slug(
    core_connection: psycopg.Connection[Any],
) -> None:
    designs, documents, things, namespace = _designs(core_connection)
    designs.apply(
        [
            api.Write(
                "board/board.json", {"title": "Board", "identity": "one"}, expect=None
            ),
            api.Write("board/notes.txt", b"notes", expect=None),
        ]
    )
    number = things.thing("board")
    assert number is not None
    assert namespace.described == ["board"]
    for name in documents.names():
        file = file_id(core_connection, name="design/" + name)
        assert file is not None
        row = _record(core_connection, file)
        assert row["root"] == number
        assert row["retired_at"] is None


@pytest.mark.parametrize("removed", [False, True])
def test_adopting_existing_documents_moves_all_design_files_under_the_first_thing(
    core_connection: psycopg.Connection[Any],
    removed: bool,
) -> None:
    documents = api.RecordStore(core_connection, prefix="design", actor="writer")
    revision = documents.write_bytes(
        "board/notes.txt", b"written before the design", expect=None
    )
    notes = file_id(core_connection, name="design/board/notes.txt")
    assert notes is not None
    assert _record(core_connection, notes)["root"] is None
    if removed:
        documents.delete("board/notes.txt", expect=revision)
    things = api.RecordThings(core_connection, type="design", actor="writer")
    designs = api.DesignDocuments(documents, _Namespace(), things)

    designs.write_json(
        "board/board.json", {"title": "Board", "identity": "one"}, expect=None
    )

    number = things.thing("board")
    assert number is not None
    board = file_id(core_connection, name="design/board/board.json")
    assert board is not None
    assert _record(core_connection, notes)["root"] == number
    assert _record(core_connection, board)["root"] == number
    assert documents.revision("board/notes.txt") == (None if removed else revision)


def test_an_identity_change_moves_all_design_files_under_the_new_thing(
    core_connection: psycopg.Connection[Any],
) -> None:
    designs, documents, things, _ = _designs(core_connection)
    designs.apply(
        [
            api.Write(
                "board/board.json", {"title": "Old", "identity": "one"}, expect=None
            ),
            api.Write("board/notes.txt", b"unchanged notes", expect=None),
            api.Write(
                "other/board.json", {"title": "Other", "identity": "one"}, expect=None
            ),
        ]
    )
    old = things.thing("board")
    other = things.thing("other")
    assert old is not None and other is not None
    revision = documents.revision("board/notes.txt")
    designs.write_json(
        "board/board.json", {"title": "New", "identity": "two"}, expect=api.ANY
    )
    new = things.thing("board")
    assert new is not None and new != old
    assert _record(core_connection, old)["retired_at"] is not None
    assert things.slug_of(old) is None
    assert documents.revision("board/notes.txt") == revision
    for name in documents.names("board/"):
        file = file_id(core_connection, name="design/" + name)
        assert file is not None
        row = _record(core_connection, file)
        assert row["root"] == new
        assert row["retired_at"] is None
    other_file = file_id(core_connection, name="design/other/board.json")
    assert other_file is not None
    assert _record(core_connection, other_file)["root"] == other


def test_a_file_of_no_design_is_rootless(
    core_connection: psycopg.Connection[Any],
) -> None:
    designs, _, _, namespace = _designs(core_connection)
    designs.write_json("catalog.json", [1, 2], expect=None)
    file = file_id(core_connection, name="design/catalog.json")
    assert file is not None
    assert _record(core_connection, file)["root"] is None
    assert namespace.described == []


def test_a_failing_description_rolls_back_files_placeholders_and_aliases(
    core_connection: psycopg.Connection[Any],
) -> None:
    designs, documents, things, namespace = _designs(core_connection)
    before = _snapshot(core_connection)
    namespace.fail = True
    with pytest.raises(RuntimeError, match="Describe failed"):
        designs.write_json("board/board.json", {"title": "Board"}, expect=None)
    assert _snapshot(core_connection) == before
    assert documents.names() == []
    assert things.thing("board") is None


def test_a_failing_keeper_rolls_back_the_document_unit(
    core_connection: psycopg.Connection[Any],
) -> None:
    class FailingThings(api.RecordThings):
        def keep(self, slug: str, described: api.Described) -> int:
            raise RuntimeError("Keep failed; repair the keeper before retrying")

    documents = api.RecordStore(core_connection, prefix="design", actor="writer")
    things = FailingThings(core_connection, type="design", actor="writer")
    designs = api.DesignDocuments(documents, _Namespace(), things)
    before = _snapshot(core_connection)
    with pytest.raises(RuntimeError, match="Keep failed"):
        designs.write_json("board/board.json", {"title": "Board"}, expect=None)
    assert _snapshot(core_connection) == before
    assert documents.names() == []
    assert things.thing("board") is None


@pytest.mark.parametrize(
    "identities",
    [
        (None, None),
        ("old", "new"),
        (None, "new"),
        ("old", None),
        ("one", "one"),
        ("", ""),
    ],
)
def test_putting_a_removed_design_reuses_its_thing_only_for_a_matching_non_none_identity(
    core_connection: psycopg.Connection[Any],
    identities: tuple[str | None, str | None],
) -> None:
    designs, _, things, _ = _designs(core_connection)
    old_identity, new_identity = identities
    board = {"title": "Board", "identity": old_identity}
    designs.write_json("board/board.json", board, expect=None)
    number = things.thing("board")
    assert number is not None
    designs.delete("board/board.json", expect=api.ANY)
    assert things.thing("board") == number
    assert things.slug_of(number) == "board"
    assert _record(core_connection, number)["retired_at"] is not None
    designs.write_json(
        "board/board.json", {"title": "New", "identity": new_identity}, expect=None
    )
    new = things.thing("board")
    assert new is not None
    assert things.slug_of(new) == "board"
    assert _record(core_connection, new)["retired_at"] is None
    if old_identity is not None and old_identity == new_identity:
        assert new == number
    else:
        assert new != number
        assert things.slug_of(number) is None
        assert _record(core_connection, number)["retired_at"] is not None
    file = file_id(core_connection, name="design/board/board.json")
    assert file is not None
    assert _record(core_connection, file)["root"] == new


def _second(connection: psycopg.Connection[Any]) -> psycopg.Connection[Any]:
    """Another connection to the same scratch database."""
    return psycopg.connect(
        make_conninfo(connection.info.dsn, password=connection.info.password)
    )


def test_writers_of_two_designs_do_not_wait_for_each_other(
    core_connection: psycopg.Connection[Any],
) -> None:
    first = api.RecordStore(core_connection, prefix="design", actor="writer")
    first.write_json("one/board.json", {"n": 1}, expect=None)
    with _second(core_connection) as other:
        other.execute("SET lock_timeout = '2s'")
        second = api.RecordStore(other, prefix="design", actor="writer")
        second.write_json("two/board.json", {"n": 2}, expect=None)
        other.commit()
    assert first.names() == ["one/board.json", "two/board.json"]


def test_writers_of_two_files_under_one_path_do_not_wait_for_each_other(
    core_connection: psycopg.Connection[Any],
) -> None:
    first = api.RecordStore(core_connection, prefix="design", actor="writer")
    first.write_json("designs/one/board.json", {"n": 1}, expect=None)
    with _second(core_connection) as other:
        other.execute("SET lock_timeout = '2s'")
        second = api.RecordStore(other, prefix="design", actor="writer")
        second.write_json("designs/two/board.json", {"n": 2}, expect=None)
        second.write_json("designs/one/notes.json", {"n": 3}, expect=None)


@pytest.mark.parametrize("name", ["designs/one", "designs", "designs/one/board.json/x"])
def test_a_writer_waits_for_a_writer_above_or_below_its_name(
    core_connection: psycopg.Connection[Any], name: str
) -> None:
    first = api.RecordStore(core_connection, prefix="design", actor="writer")
    first.write_json("designs/one/board.json", {"n": 1}, expect=None)
    with _second(core_connection) as other:
        other.execute("SET lock_timeout = '200ms'")
        second = api.RecordStore(other, prefix="design", actor="writer")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            second.write_bytes(name, b"x", expect=api.ANY)


def test_two_writers_of_one_design_wait_for_each_other(
    core_connection: psycopg.Connection[Any],
) -> None:
    designs, _, _, _ = _designs(core_connection)
    designs.apply([api.Write("one/board.json", {"title": "One"}, expect=None)])
    with _second(core_connection) as other:
        other.execute("SET lock_timeout = '200ms'")
        second, _, _, _ = _designs(other)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            second.apply([api.Write("one/notes.json", {"n": 2}, expect=None)])


def test_the_directory_rule_is_checked_without_listing_the_prefix(
    core_connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = api.RecordStore(core_connection, prefix="design", actor="writer")
    store.write_json("one/a/board.json", {"n": 1}, expect=None)
    store.write_json("two/board.json", {"n": 2}, expect=None)
    listed: list[str] = []
    names = store.names

    def recorded(prefix: str = "") -> list[str]:
        listed.append(prefix)
        return names(prefix)

    monkeypatch.setattr(store, "names", recorded)
    with pytest.raises(api.BadName):
        store.write_bytes("one/a", b"x", expect=api.ANY)
    with pytest.raises(api.BadName):
        store.write_bytes("one/a/board.json/below.txt", b"x", expect=api.ANY)
    with pytest.raises(api.BadName):
        store.write_bytes("one", b"x", expect=api.ANY)
    store.write_json("one/a/second.json", {"n": 3}, expect=None)
    assert listed and "" not in listed
