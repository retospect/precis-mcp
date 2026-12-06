"""The contract of a document store, as one function over a factory.

    check_store(make, api)

``make()`` gives a fresh, empty store. ``api`` is the module (or any
object) that holds what a caller needs beside the store: ``ANY``, ``Write``,
``Delete``, ``Restore``, ``Document``, ``Version``, ``BadName``, ``BadDocument``,
``DocumentMissing`` and ``RevisionConflict``. Each check in :data:`CHECKS` is one rule, takes
``(store, api)`` and wants a store of its own.

The interface the checks hold a store to::

    atomic: bool
    history: bool
    names(prefix="") -> list[str]                 sorted
    revision(name) -> str | None                  None: no such document
    versions(name) -> list[Version]               newest first
    read(name, revision=None) -> Document                        name, revision, json or data
    read_json(name) -> Any
    read_bytes(name) -> bytes
    write_json(name, value, *, expect) -> str     the new revision
    write_bytes(name, data, *, expect) -> str
    delete(name, *, expect) -> None
    restore(name, revision, *, expect) -> str
    apply(changes) -> dict[str, str | None]       Write, Delete and Restore, one unit

This file imports the standard library only and nothing of the package it
lies in, so that it is copied as it is to wherever a store is built. It
does not need pytest: a failed rule is an ``AssertionError``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import FrozenInstanceError, is_dataclass
from datetime import datetime, timedelta
from typing import Any

__all__ = ["CHECKS", "check_store"]


def _raises(error: type[BaseException], call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:  # fmt: skip
    """The exception of kind ``error`` that the call raises; any other
    exception goes through, and no exception is a failure."""
    try:
        call(*args, **kwargs)
    except error as exc:
        return exc
    name = getattr(call, "__name__", repr(call))
    raise AssertionError(f"{name}{args!r} did not raise {error.__name__}")


def _state(store: Any) -> dict[str, Any]:
    """Every document of the store with its revision and content."""
    state = {}
    for name in store.names():
        document = store.read(name)
        state[name] = (document.revision, document.json, document.data)
    return state


def a_store_says_whether_a_unit_is_atomic(store: Any, api: Any) -> None:
    assert isinstance(store.atomic, bool)


def the_errors_are_of_these_kinds(store: Any, api: Any) -> None:
    assert issubclass(api.BadName, ValueError)
    assert issubclass(api.BadDocument, ValueError)
    assert issubclass(api.DocumentMissing, KeyError)
    assert issubclass(api.RevisionConflict, RuntimeError)


def json_is_read_as_it_was_written(store: Any, api: Any) -> None:
    value = {"b": [1, 2.5, None, True], "a": {"é": "x", "n": -0.0}}
    revision = store.write_json("d/board.json", value, expect=None)
    assert isinstance(revision, str) and revision
    assert store.read_json("d/board.json") == value
    document = store.read("d/board.json")
    assert isinstance(document, api.Document)
    assert document.name == "d/board.json"
    assert document.revision == revision == store.revision("d/board.json")
    assert document.json == value and document.data is None
    assert store.names() == ["d/board.json"]


def a_json_value_is_plain(store: Any, api: Any) -> None:
    # A tuple is a list, and the order of keys is not content.
    store.write_json("a.json", {"y": (1, 2), "x": 1}, expect=None)
    assert store.read_json("a.json") == {"x": 1, "y": [1, 2]}
    assert isinstance(store.read_json("a.json")["y"], list)
    # What is read is the caller's own: changing it changes no document.
    store.read_json("a.json")["y"].append(3)
    store.read("a.json").json["y"].append(3)
    assert store.read_json("a.json") == {"x": 1, "y": [1, 2]}
    # Any JSON value is a document, null too. The name says it is JSON; the
    # fields of what `read` gives cannot.
    store.write_json("null.json", None, expect=None)
    assert store.read_json("null.json") is None
    document = store.read("null.json")
    assert document.json is None and document.data is None
    for value in (0, "", [], False):
        store.write_json("v.json", value, expect=api.ANY)
        assert store.read_json("v.json") == value
        assert type(store.read_json("v.json")) is type(value)


def bytes_are_read_as_they_were_written(store: Any, api: Any) -> None:
    data = b"\x00\xff line\n"
    revision = store.write_bytes("d/out/gerbers.zip", data, expect=None)
    assert store.read_bytes("d/out/gerbers.zip") == data
    document = store.read("d/out/gerbers.zip")
    assert document.data == data and document.json is None
    assert document.revision == revision == store.revision("d/out/gerbers.zip")
    store.write_bytes("d/empty.txt", b"", expect=None)
    assert store.read_bytes("d/empty.txt") == b""
    assert store.read("d/empty.txt").data == b""


def the_name_says_json_or_bytes(store: Any, api: Any) -> None:
    _raises(api.BadName, store.write_bytes, "a.json", b"{}", expect=api.ANY)
    _raises(api.BadName, store.write_json, "a.txt", {}, expect=api.ANY)
    _raises(api.BadDocument, store.write_bytes, "a.txt", "text", expect=api.ANY)
    unit = [api.Write("a.txt", {"not": "bytes"}, expect=api.ANY)]
    _raises(api.BadDocument, store.apply, unit)
    assert store.names() == []
    store.write_json("a.json", 1, expect=None)
    store.write_bytes("a.txt", b"1", expect=None)
    _raises(api.BadName, store.read_bytes, "a.json")
    _raises(api.BadName, store.read_json, "a.txt")


def what_json_cannot_carry_is_refused(store: Any, api: Any) -> None:
    for value in (
        {1: "a key that is not a string"},
        {"x": float("nan")},
        {"x": float("inf")},
        {"x": {1, 2}},
        {"x": b"bytes"},
        [object()],
        # a surrogate code point alone: UTF-8 cannot carry it
        {"x": "\ud800"},
        {"\udfff": 1},
    ):
        _raises(api.BadDocument, store.write_json, "a.json", value, expect=api.ANY)
        unit = [api.Write("a.json", value, expect=api.ANY)]
        _raises(api.BadDocument, store.apply, unit)
    assert store.names() == []


def a_name_is_a_relative_path_of_plain_segments(store: Any, api: Any) -> None:
    for name in (
        "",
        "/abs.json",
        "../x.json",
        "a/../b.json",
        "a//b.json",
        "a/",
        "./a.json",
        "a\\b.json",
        "a b.json",
        # a segment starts with a lower-case letter or a digit ...
        ".hidden",
        "a/.b.json",
        "_a.json",
        "-a.json",
        "a/_b.json",
        # ... does not end with a dot ...
        "a/b.",
        # ... and has no capital and no letter outside a to z.
        "A.json",
        "a/Readme.md",
        "ä.json",
    ):
        _raises(api.BadName, store.revision, name)
        _raises(api.BadName, store.read, name)
        _raises(api.BadName, store.delete, name, expect=api.ANY)
        content: Any = {} if name.endswith(".json") else b"x"
        unit = [api.Write(name, content, expect=api.ANY)]
        _raises(api.BadName, store.apply, unit)
    assert store.names() == []
    good = ["0", "a", "a.b-c_d/e1.json", "x/y/z.tar.gz"]
    for name in good:
        content = {} if name.endswith(".json") else b"x"
        store.apply([api.Write(name, content, expect=None)])
    assert store.names() == sorted(good)


def a_document_that_is_not_there(store: Any, api: Any) -> None:
    assert store.revision("no.json") is None
    missing = _raises(api.DocumentMissing, store.read, "no.json")
    assert "no.json" in str(missing)
    _raises(api.DocumentMissing, store.read_json, "no.json")
    _raises(api.DocumentMissing, store.read_bytes, "no.txt")
    _raises(api.DocumentMissing, store.delete, "no.txt", expect=api.ANY)


def every_change_says_what_it_expects(store: Any, api: Any) -> None:
    # `expect` has no default ...
    _raises(TypeError, store.write_json, "a.json", 1)
    _raises(TypeError, store.write_bytes, "a.txt", b"1")
    store.write_json("a.json", 1, expect=None)
    _raises(TypeError, store.delete, "a.json")
    _raises(TypeError, api.Write, "a.json", 2)
    _raises(TypeError, api.Delete, "a.json")
    # ... and is a revision, None or ANY.
    _raises(TypeError, store.write_json, "a.json", 2, expect=7)
    _raises(TypeError, store.delete, "a.json", expect=7)
    assert store.read_json("a.json") == 1


def expect_is_compare_and_swap(store: Any, api: Any) -> None:
    first = store.write_json("a.json", {"n": 1}, expect=None)
    absent = _raises(
        api.RevisionConflict, store.write_json, "a.json", {"n": 2}, expect=None
    )
    assert (absent.name, absent.expected, absent.found) == ("a.json", None, first)
    second = store.write_json("a.json", {"n": 2}, expect=first)
    assert second != first
    moved = _raises(
        api.RevisionConflict, store.write_json, "a.json", {"n": 3}, expect=first
    )
    assert (moved.expected, moved.found) == (first, second)
    assert store.read_json("a.json") == {"n": 2}
    # A revision is expected of a document that is not there.
    never = _raises(
        api.RevisionConflict, store.write_bytes, "b.txt", b"x", expect=first
    )
    assert (never.expected, never.found) == (first, None)
    assert store.revision("b.txt") is None
    _raises(api.RevisionConflict, store.delete, "a.json", expect=first)
    assert store.read_json("a.json") == {"n": 2}
    store.delete("a.json", expect=second)
    assert store.names() == []
    assert store.write_json("a.json", {}, expect=api.ANY)
    assert store.write_json("a.json", {"n": 1}, expect=api.ANY)
    store.delete("a.json", expect=api.ANY)
    assert store.names() == []


def a_revision_names_one_state(store: Any, api: Any) -> None:
    first = store.write_json("a.json", {"n": 1}, expect=None)
    assert store.revision("a.json") == first == store.read("a.json").revision
    second = store.write_json("a.json", {"n": 2}, expect=first)
    assert second != first
    assert store.revision("a.json") == second == store.read("a.json").revision
    one = store.write_bytes("a.txt", b"1", expect=None)
    two = store.write_bytes("a.txt", b"2", expect=one)
    assert two != one and store.revision("a.txt") == two


def names_are_listed_sorted_and_by_prefix(store: Any, api: Any) -> None:
    for name in (
        "b/checks/0002.json",
        "b/checks/0001.json",
        "b/board.json",
        "a/board.json",
    ):
        store.write_json(name, {}, expect=None)
    store.write_bytes("b/notes.jsonl", b"", expect=None)
    assert store.names("b/checks/") == ["b/checks/0001.json", "b/checks/0002.json"]
    assert store.names("b/") == [
        "b/board.json",
        "b/checks/0001.json",
        "b/checks/0002.json",
        "b/notes.jsonl",
    ]
    # A prefix is of the name, not of its segments.
    assert store.names("b/c") == ["b/checks/0001.json", "b/checks/0002.json"]
    assert store.names("c") == []
    store.delete("b/checks/0001.json", expect=api.ANY)
    store.delete("b/checks/0002.json", expect=api.ANY)
    assert store.names("b/checks/") == []
    assert store.names() == ["a/board.json", "b/board.json", "b/notes.jsonl"]


def a_unit_is_several_changes(store: Any, api: Any) -> None:
    assert store.apply([]) == {}
    old = store.write_json("d/a.json", 1, expect=None)
    gone = store.write_bytes("d/gone.txt", b"x", expect=None)
    made = store.apply(
        [
            api.Write("d/a.json", 2, expect=old),
            api.Write("d/new.txt", b"n", expect=None),
            api.Delete("d/gone.txt", expect=gone),
            api.Write("e/b.json", [1], expect=api.ANY),
        ]
    )
    assert set(made) == {"d/a.json", "d/new.txt", "d/gone.txt", "e/b.json"}
    assert made["d/gone.txt"] is None
    assert made["d/a.json"] != old
    for name in ("d/a.json", "d/new.txt", "e/b.json"):
        assert made[name] == store.revision(name)
    assert store.names() == ["d/a.json", "d/new.txt", "e/b.json"]
    assert store.read_json("d/a.json") == 2
    assert store.read_bytes("d/new.txt") == b"n"


def a_unit_that_is_refused_changes_nothing(store: Any, api: Any) -> None:
    kept = store.write_json("d/a.json", 1, expect=None)
    old = store.write_bytes("d/b.txt", b"a", expect=None)
    store.write_bytes("d/b.txt", b"b", expect=old)
    store.write_bytes("d/gone.txt", b"x", expect=None)
    before = _state(store)

    def first() -> list[Any]:
        # Changes that would be made if the unit were not checked whole.
        return [
            api.Write("d/a.json", 2, expect=kept),
            api.Write("d/new.json", {}, expect=None),
            api.Delete("d/gone.txt", expect=api.ANY),
        ]

    for error, last in (
        (api.RevisionConflict, api.Write("d/c.json", 1, expect=kept)),
        (api.RevisionConflict, api.Write("d/b.txt", b"c", expect=None)),
        (api.RevisionConflict, api.Delete("d/b.txt", expect=old)),
        (api.DocumentMissing, api.Delete("d/c.txt", expect=api.ANY)),
        (api.BadName, api.Write("d/C.json", 1, expect=api.ANY)),
        (api.BadName, api.Delete("../c.txt", expect=api.ANY)),
        (api.BadDocument, api.Write("d/c.json", {"x": float("nan")}, expect=api.ANY)),
        (api.BadDocument, api.Write("d/c.txt", "text", expect=api.ANY)),
        (TypeError, api.Write("d/c.json", 1, expect=7)),
        (TypeError, ("d/c.json", 1)),
        # No two changes of one unit name the same document.
        (ValueError, api.Write("d/a.json", 3, expect=api.ANY)),
        (ValueError, api.Delete("d/new.json", expect=api.ANY)),
    ):
        _raises(error, store.apply, [*first(), last])
        assert _state(store) == before, (error.__name__, last)
    # The same unit without its last change is made.
    store.apply(first())
    assert store.names() == ["d/a.json", "d/b.txt", "d/new.json"]
    assert store.read_json("d/a.json") == 2


def a_name_is_not_a_directory_of_another(store: Any, api: Any) -> None:
    # `a` and `a/b.json` are not both documents, in any store, so that any
    # set of documents can be kept as files in a directory.
    store.write_json("a/b.json", 1, expect=None)
    store.write_bytes("c", b"x", expect=None)
    store.write_json("p/q/r.json", 1, expect=None)
    before = _state(store)
    # Against the documents that are there, both ways and at any depth ...
    _raises(api.BadName, store.write_bytes, "a", b"x", expect=api.ANY)
    _raises(api.BadName, store.write_bytes, "a", b"x", expect=None)
    _raises(api.BadName, store.write_json, "c/d.json", 1, expect=api.ANY)
    _raises(api.BadName, store.write_bytes, "c/d/e.txt", b"x", expect=None)
    _raises(api.BadName, store.write_bytes, "p", b"x", expect=None)
    _raises(api.BadName, store.write_bytes, "p/q", b"x", expect=None)
    _raises(api.BadName, store.write_bytes, "p/q/r.json/s", b"x", expect=None)
    # ... and in a unit, of which then nothing is made.
    for clash in (
        api.Write("a", b"x", expect=None),
        api.Write("c/d.json", 1, expect=None),
    ):
        _raises(api.BadName, store.apply, [api.Write("z.json", 1, expect=None), clash])
        _raises(api.BadName, store.apply, [clash, api.Write("z.json", 1, expect=None)])
    # Against the other names the unit writes, in either order.
    below = api.Write("n/m.json", 1, expect=None)
    deep = api.Write("n/m/o/p.txt", b"x", expect=None)
    for above in (
        api.Write("n", b"x", expect=None),
        api.Write("n/m", b"x", expect=None),
    ):
        for other in (below, deep) if above.name == "n" else (deep,):
            _raises(api.BadName, store.apply, [above, other])
            _raises(api.BadName, store.apply, [other, above])
    # What is there counts as it is before the unit, also when the unit
    # removes it: no order of the changes makes such a unit legal.
    gone = api.Delete("c", expect=api.ANY)
    _raises(api.BadName, store.apply, [gone, api.Write("c/d.json", 1, expect=None)])
    _raises(api.BadName, store.apply, [api.Write("c/d.json", 1, expect=None), gone])
    gone = api.Delete("a/b.json", expect=api.ANY)
    _raises(api.BadName, store.apply, [gone, api.Write("a", b"x", expect=None)])
    assert _state(store) == before
    # A name that would be a directory, or would lie under a document, is
    # a legal name of a document that is not there.
    assert store.revision("a") is None
    assert store.revision("c/d.json") is None
    _raises(api.DocumentMissing, store.read, "p/q")
    _raises(api.DocumentMissing, store.delete, "c/d.json", expect=api.ANY)
    # In two units it is made.
    store.delete("c", expect=api.ANY)
    store.write_json("c/d.json", 1, expect=None)
    store.delete("a/b.json", expect=api.ANY)
    store.write_bytes("a", b"x", expect=None)
    assert store.names() == ["a", "c/d.json", "p/q/r.json"]
    # A name that only begins like another is no directory of it, and a
    # document that is there is written again.
    store.write_bytes("a.b", b"x", expect=None)
    store.write_bytes("a-b/c", b"x", expect=None)
    store.write_json("c.json", 1, expect=None)
    store.write_bytes("p/q/r", b"x", expect=None)
    store.write_json("c/d.json", 2, expect=api.ANY)
    store.apply(
        [
            api.Write("p/q/r.json", 2, expect=api.ANY),
            api.Write("p/q/s.json", 1, expect=None),
            api.Write("p/t.json", 1, expect=None),
        ]
    )
    assert store.names() == [
        "a",
        "a-b/c",
        "a.b",
        "c.json",
        "c/d.json",
        "p/q/r",
        "p/q/r.json",
        "p/q/s.json",
        "p/t.json",
    ]


def a_revision_is_the_sha256_of_the_document(store: Any, api: Any) -> None:
    # Computed with hashlib.sha256(data).hexdigest(). For JSON, data was
    # json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    # allow_nan=False).encode("utf-8"). For bytes it was the input itself.
    examples = [
        ({}, "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"),
        (
            {"z": {"é": False, "a": True}, "a": 2},
            "572d74eb429a08317945e47ef2600953feb69fe4b7f5402ea71851ebf25d9686",
        ),
        ("café", "28380feb8724d669bc8d4cf5b5a5bb1adbdc61b81ebd06f3fabc567b4f3b0fc5"),
        (
            'a\n\x01"\\b',
            "27c300c72c9862c66866e3d77fcb0d88d3d4106f7fcf5aabf86e44ccf35e2b09",
        ),
        (1, "6b86b273ff34fce19d6b804eff5a3f5747ada4eaa22f1d49c01e52ddb7875b4b"),
        (1.0, "d0ff5974b6aa52cf562bea5921840c032a860a91a3512f7fe8f768f6bbe005f6"),
        (-0.0, "c26617c7ccbcaa6631b45d851b8cf56e21d2ca624bdb1193afdbd4b560702cec"),
        (
            [0.1, 1e-7, 1e16],
            "0f5c4264fef101a95e94b9d140dffd7e7f8a5a57d5ba9725ea2d2943bdfe0249",
        ),
        (None, "74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b"),
        (
            b"\x00\xff\n",
            "712450d3c4a79eea9509e75dc1dacdeff58034df538536cfae2da882bd8a0c50",
        ),
    ]
    for value, digest in examples:
        if isinstance(value, bytes):
            name, write = "data.bin", store.write_bytes
        else:
            name, write = "value.json", store.write_json
        assert write(name, value, expect=api.ANY) == digest
        assert store.revision(name) == store.read(name).revision == digest
        other = "unit/" + name
        assert store.apply([api.Write(other, value, expect=api.ANY)]) == {other: digest}
        assert store.revision(other) == store.read(other).revision == digest


def _revisions(store: Any, api: Any, name: str) -> list[str | None]:
    versions = store.versions(name)
    assert isinstance(versions, list)
    times = []
    for version in versions:
        assert isinstance(version, api.Version)
        assert version.by is None or isinstance(version.by, str)
        if version.at is not None:
            assert isinstance(
                version.at, datetime
            ) and version.at.utcoffset() == timedelta(0)
            times.append(version.at)
    assert times == sorted(times, reverse=True)
    return [version.revision for version in versions]


def a_store_lists_the_states_it_keeps(store: Any, api: Any) -> None:
    assert isinstance(store.history, bool)
    version = api.Version(revision=None, at=None, by=None)
    assert is_dataclass(version)
    _raises(FrozenInstanceError, setattr, version, "by", "writer")
    name = "board.json"
    assert store.versions(name) == []
    first = store.write_json(name, {"a": 1, "b": 2}, expect=None)
    assert _revisions(store, api, name) == [first]
    original = store.versions(name)
    assert store.write_json(name, {"b": 2, "a": 1}, expect=first) == first
    assert _revisions(store, api, name) == [first]
    if store.history:
        assert store.versions(name) == original
    second = store.write_json(name, None, expect=first)
    assert _revisions(store, api, name) == (
        [second, first] if store.history else [second]
    )
    current = store.read(name, revision=second)
    assert (current.name, current.revision, current.json, current.data) == (
        name,
        second,
        None,
        None,
    )
    if store.history:
        old = store.read(name, revision=first)
        assert (old.name, old.revision, old.json, old.data) == (
            name,
            first,
            {"a": 1, "b": 2},
            None,
        )
        old.json.clear()
        assert store.read(name, first).json == {"a": 1, "b": 2}
    else:
        _raises(api.DocumentMissing, store.read, name, revision=first)
        _raises(api.DocumentMissing, store.restore, name, first, expect=second)
    assert store.write_json(name, {"a": 1, "b": 2}, expect=second) == first
    assert _revisions(store, api, name) == (
        [first, second, first] if store.history else [first]
    )
    if store.history:
        assert store.restore(name, second, expect=first) == second
        assert store.revision(name) == second and store.read_json(name) is None
        assert _revisions(store, api, name) == [second, first, second, first]


def a_removed_document_can_be_read_and_restored_if_its_state_is_kept(
    store: Any, api: Any
) -> None:
    name = "out.bin"
    revision = store.write_bytes(name, b"old", expect=None)
    store.delete(name, expect=revision)
    _raises(api.DocumentMissing, store.read, name)
    assert store.revision(name) is None and name not in store.names()
    if store.history:
        assert _revisions(store, api, name) == [None, revision]
        old = store.read(name, revision)
        assert (old.name, old.revision, old.data, old.json) == (
            name,
            revision,
            b"old",
            None,
        )
        _raises(api.RevisionConflict, store.restore, name, revision, expect=revision)
        assert store.restore(name, revision, expect=None) == revision
        assert _revisions(store, api, name) == [revision, None, revision]
        assert store.read_bytes(name) == b"old"
    else:
        assert store.versions(name) == []
        _raises(api.DocumentMissing, store.read, name, revision)
        _raises(api.DocumentMissing, store.restore, name, revision, expect=None)


def a_restore_checks_the_name_revision_and_expectation(store: Any, api: Any) -> None:
    name = "a.json"
    revision = store.write_json(name, 1, expect=None)
    other = store.write_json("b.json", 2, expect=None)
    _raises(TypeError, api.Restore, name, revision)
    _raises(TypeError, api.Restore, name, revision, api.ANY)
    _raises(TypeError, store.restore, name, revision)
    _raises(TypeError, store.restore, name, revision, api.ANY)
    _raises(TypeError, store.restore, name, revision, expect=7)
    _raises(TypeError, store.read_json, name, revision=revision)
    _raises(TypeError, store.read_bytes, "out.bin", revision=revision)
    before = store.versions(name)
    for bad in ("A.json", "../a.json"):
        _raises(api.BadName, store.versions, bad)
        _raises(api.BadName, store.read, bad, revision=revision)
        _raises(api.BadName, store.restore, bad, revision, expect=None)
        _raises(api.BadName, store.apply, [api.Restore(bad, revision, expect=None)])
    for target in (name, "absent.json"):
        _raises(api.DocumentMissing, store.read, target, revision=other)
        _raises(api.DocumentMissing, store.restore, target, other, expect=api.ANY)
    for expect in (None, other):
        exc = _raises(
            api.RevisionConflict, store.restore, name, revision, expect=expect
        )
        assert (exc.name, exc.expected, exc.found) == (name, expect, revision)
    assert store.restore(name, revision, expect=revision) == revision
    assert store.versions(name) == before


def a_restore_and_a_write_are_one_unit(store: Any, api: Any) -> None:
    first = store.write_json("a.json", 1, expect=None)
    second = store.write_json("a.json", 2, expect=first)
    target = first if store.history else second
    restore = api.Restore("a.json", target, expect=second)
    write = api.Write("b.json", 1, expect=None)
    before = store.versions("a.json")
    for error, changes in (
        (api.RevisionConflict, [restore, api.Write("b.json", 1, expect=second)]),
        (api.RevisionConflict, [write, api.Restore("a.json", target, expect=first)]),
        (api.DocumentMissing, [write, api.Restore("absent.json", target, expect=None)]),
        (ValueError, [restore, api.Write("a.json", 3, expect=second)]),
        (ValueError, [restore, api.Delete("a.json", expect=second)]),
        (ValueError, [restore, restore]),
        (api.BadName, [restore, api.Write("a.json/sub", b"", expect=None)]),
    ):
        _raises(error, store.apply, changes)
        assert store.versions("a.json") == before and store.versions("b.json") == []
        assert store.read_json("a.json") == 2 and store.names() == ["a.json"]
    if not store.history:
        _raises(
            api.DocumentMissing,
            store.apply,
            [write, api.Restore("a.json", first, expect=second)],
        )
        assert store.versions("b.json") == []
    assert store.apply([write, restore]) == {"a.json": target, "b.json": first}
    assert store.read_json("a.json") == (1 if store.history else 2)
    assert store.read_json("b.json") == 1
    if store.history:
        assert _revisions(store, api, "a.json") == [first, second, first]
    else:
        assert store.versions("a.json") == before


def a_restore_obeys_the_name_rules_of_a_write(store: Any, api: Any) -> None:
    revision = store.write_bytes("a", b"a", expect=None)
    store.delete("a", expect=revision)
    child = store.write_bytes("a/b", b"b", expect=None)
    _raises(api.BadName, store.restore, "a", revision, expect=None)
    _raises(
        api.BadName,
        store.apply,
        [api.Delete("a/b", expect=child), api.Restore("a", revision, expect=None)],
    )
    assert store.names() == ["a/b"]
    store.delete("a/b", expect=child)
    store.write_bytes("a", b"a", expect=None)
    _raises(api.BadName, store.restore, "a/b", child, expect=None)
    assert store.names() == ["a"]


#: The rules, each a function of ``(store, api)`` on a fresh store.
CHECKS: tuple[Callable[[Any, Any], None], ...] = (
    a_store_says_whether_a_unit_is_atomic,
    the_errors_are_of_these_kinds,
    json_is_read_as_it_was_written,
    a_json_value_is_plain,
    bytes_are_read_as_they_were_written,
    the_name_says_json_or_bytes,
    what_json_cannot_carry_is_refused,
    a_name_is_a_relative_path_of_plain_segments,
    a_document_that_is_not_there,
    every_change_says_what_it_expects,
    expect_is_compare_and_swap,
    a_revision_names_one_state,
    names_are_listed_sorted_and_by_prefix,
    a_unit_is_several_changes,
    a_unit_that_is_refused_changes_nothing,
    a_name_is_not_a_directory_of_another,
    a_revision_is_the_sha256_of_the_document,
    a_store_lists_the_states_it_keeps,
    a_removed_document_can_be_read_and_restored_if_its_state_is_kept,
    a_restore_checks_the_name_revision_and_expectation,
    a_restore_and_a_write_are_one_unit,
    a_restore_obeys_the_name_rules_of_a_write,
)


def check_store(make: Callable[[], Any], api: Any) -> None:
    """Hold a store to the contract: every rule of :data:`CHECKS`, each on
    a fresh store from ``make()``. An ``AssertionError`` names the first
    rule that does not hold."""
    for check in CHECKS:
        try:
            check(make(), api)
        except AssertionError as exc:
            raise AssertionError(f"{check.__name__}: {exc}") from exc
