"""Ordered SQL parameters and savepoint ownership without a database connection."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from psycopg.pq import TransactionStatus

import precis.docstore as api


@dataclass
class _Cursor:
    rows: list[tuple[Any, ...]]

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


class _FileConflict(psycopg.Error):
    sqlstate = "PDC01"

    def __init__(self, name: str, found: str | None) -> None:
        quoted = name.replace("\\", "\\\\").replace("'", "''")
        literal = ("E" if "\\" in name else "") + f"'{quoted}'"
        self._details = SimpleNamespace(
            message_primary=f"File conflict for {literal}: read the present blob and retry with its key",
            message_detail="none" if found is None else found,
        )
        super().__init__(self._details.message_primary)

    @property
    def diag(self) -> Any:
        return self._details


class _Connection:
    """Record statements and model only transaction ownership and file/blob writes.

    The real SQL semantics are covered by the separate database tests.
    """

    def __init__(self, *, autocommit: bool = False, idle: bool = True) -> None:
        self.autocommit = autocommit
        self.info = SimpleNamespace(
            transaction_status=TransactionStatus.IDLE
            if idle
            else TransactionStatus.INTRANS
        )
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.files: dict[str, tuple[int, bytes | None]] = {}
        self.blobs: dict[bytes, tuple[bytes, str]] = {}
        self.commits = 0
        self.rollbacks = 0
        self.conflict: _FileConflict | None = None

    def execute(self, query: str, parameters: tuple[Any, ...] = ()) -> _Cursor:
        self.statements.append((query, parameters))
        if query == "BEGIN" or not self.autocommit:
            self.info.transaction_status = TransactionStatus.INTRANS
        if query.startswith("SELECT core._file_names("):
            return _Cursor(
                [
                    (name,)
                    for name, (_, blob) in sorted(self.files.items())
                    if blob is not None and name.startswith(parameters[0])
                ]
            )
        if query.startswith("SELECT core._file_id("):
            entry = self.files.get(parameters[0])
            return _Cursor([(None if entry is None else entry[0],)])
        if query.startswith("SELECT blob FROM core.record"):
            return _Cursor(
                [
                    (blob,)
                    for number, blob in self.files.values()
                    if number == parameters[0]
                ]
            )
        if query.startswith("SELECT core._blob_put("):
            content, media = parameters
            key = hashlib.sha256(content).digest()
            self.blobs.setdefault(key, (content, media))
            return _Cursor([(key,)])
        if "core._file_set(" in query:
            _, names, blobs, *_ = parameters
            for name, blob in zip(names, blobs, strict=True):
                number = (
                    self.files[name][0] if name in self.files else len(self.files) + 1
                )
                self.files[name] = (number, blob)
                # Fail after a partial write; the caller must roll its savepoint back.
                if self.conflict is not None:
                    raise self.conflict
            return _Cursor([(self.files[name][0],) for name in names])
        if query in {"BEGIN", "SELECT 1"} or "pg_advisory_xact_lock" in query:
            return _Cursor([])
        raise AssertionError(f"Unexpected SQL in the recording connection: {query}")

    @contextmanager
    def transaction(self) -> Iterator[None]:
        outer = self.info.transaction_status == TransactionStatus.IDLE
        self.info.transaction_status = TransactionStatus.INTRANS
        files, blobs = self.files.copy(), self.blobs.copy()
        try:
            yield
        except BaseException:
            self.files, self.blobs = files, blobs
            self.rollbacks += 1
            raise
        else:
            if outer:
                self.commits += 1
                self.info.transaction_status = TransactionStatus.IDLE


def _store(
    connection: _Connection, *, prefix: str = "design", **kwargs: Any
) -> api.RecordStore:
    return api.RecordStore(
        cast(psycopg.Connection[Any], connection),
        prefix=prefix,
        actor="writer",
        **kwargs,
    )


def test_two_writes_put_canonical_blobs_then_set_files_once_in_input_order() -> None:
    connection = _Connection()
    asked: list[str] = []

    def root(name: str) -> int | None:
        asked.append(name)
        return 12 if name == "z.json" else None

    documents = _store(connection, root_of=root)
    made = documents.apply(
        [
            api.Write("z.json", {"é": 2, "a": 1.0}, expect=None),
            api.Write("a.txt", b"\x00\xff", expect=api.ANY),
        ]
    )

    json_bytes = '{"a":1.0,"é":2}'.encode()
    keys = [hashlib.sha256(json_bytes).digest(), hashlib.sha256(b"\x00\xff").digest()]
    blob_calls = [
        parameters
        for statement, parameters in connection.statements
        if "core._blob_put(" in statement
    ]
    assert blob_calls == [
        (json_bytes, "application/json"),
        (b"\x00\xff", "application/octet-stream"),
    ]
    batches = [
        (statement, parameters)
        for statement, parameters in connection.statements
        if "core._file_set(" in statement
    ]
    assert len(batches) == 1
    statement, parameters = batches[0]
    assert "unnest(" in statement
    assert "WITH ORDINALITY" in statement and "ORDER BY" in statement
    assert parameters == (
        "writer",
        ["design/z.json", "design/a.txt"],
        keys,
        [None, None],
        [False, True],
        [12, None],
    )
    assert asked == ["z.json", "a.txt"]
    assert made == {"z.json": keys[0].hex(), "a.txt": keys[1].hex()}
    batch_index = next(
        i
        for i, (query, _) in enumerate(connection.statements)
        if "core._file_set(" in query
    )
    assert all(
        "core._blob_put(" not in query
        for query, _ in connection.statements[batch_index + 1 :]
    )


def test_a_revision_expectation_is_passed_as_the_full_blob_key() -> None:
    connection = _Connection()
    old = hashlib.sha256(b"old").digest()
    connection.files["design/a.txt"] = (1, old)
    connection.blobs[old] = (b"old", "application/octet-stream")
    documents = _store(connection)

    documents.write_bytes("a.txt", b"new", expect=old.hex())

    batch = next(
        parameters
        for query, parameters in connection.statements
        if "core._file_set(" in query
    )
    assert batch[3] == [old]
    assert batch[4] == [False]


@pytest.mark.parametrize("found", [None, "e" * 64])
@pytest.mark.parametrize("prefix", ["design", "", "UPPER/quoted'\\prefix"])
def test_a_database_file_conflict_becomes_a_named_revision_conflict_and_rolls_back_blobs(
    found: str | None,
    prefix: str,
) -> None:
    connection = _Connection()
    connection.conflict = _FileConflict(prefix + "/b.json", found)
    documents = _store(connection, prefix=prefix)
    with pytest.raises(api.RevisionConflict) as raised:
        documents.apply(
            [api.Write("a.json", 1, expect=None), api.Write("b.json", 2, expect=None)]
        )
    assert raised.value.name == "b.json"
    assert raised.value.expected is None
    assert raised.value.found == found
    assert raised.value.__cause__ is connection.conflict
    assert connection.files == {}
    assert connection.blobs == {}
    assert connection.rollbacks == 1
    assert connection.commits == 0


@pytest.mark.parametrize("prefix", ["", "UPPER/quoted'\\prefix"])
def test_an_empty_or_arbitrary_prefix_is_used_verbatim(prefix: str) -> None:
    connection = _Connection()
    documents = _store(connection, prefix=prefix)
    documents.write_json("a.json", "content", expect=None)
    assert list(connection.files) == [prefix + "/a.json"]
    assert documents.names() == ["a.json"]


@pytest.mark.parametrize("autocommit", [False, True])
@pytest.mark.parametrize("idle", [False, True])
def test_apply_leaves_the_callers_transaction_open_without_committing(
    autocommit: bool,
    idle: bool,
) -> None:
    connection = _Connection(autocommit=autocommit, idle=idle)
    _store(connection).write_json("a.json", 1, expect=None)
    assert connection.commits == 0
    assert connection.info.transaction_status == TransactionStatus.INTRANS
    queries = [query for query, _ in connection.statements]
    assert queries.count("BEGIN") == int(idle and autocommit)
    assert queries.count("SELECT 1") == int(idle and not autocommit)


def test_an_empty_record_unit_sends_no_statements() -> None:
    connection = _Connection()
    assert _store(connection).apply([]) == {}
    assert connection.statements == []


def test_a_directory_writer_gives_up_on_a_lock_another_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fcntl = pytest.importorskip("fcntl")
    from precis.docstore import _documents

    store = api.DirectoryStore(tmp_path / "docs", create=True)
    monkeypatch.setattr(_documents, "_LOCK_WAIT", 0.1)
    held = os.open(store.root, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TimeoutError, match="another writer"):
            store.write_bytes("a.txt", b"x", expect=None)
    finally:
        os.close(held)
    store.write_bytes("a.txt", b"x", expect=None)
