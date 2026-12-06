"""Named files on core records, inside the caller's transaction."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, cast

import psycopg
from mcp_dispatch_pg.blob import blob_put
from mcp_dispatch_pg.file import file_id, file_names, file_versions
from psycopg.pq import TransactionStatus

from ._documents import (
    _REMOVE,
    ANY,
    Delete,
    DirectoryStore,
    Document,
    DocumentMissing,
    MemoryStore,
    Restore,
    RevisionConflict,
    Version,
    Write,
    _above,
    _bytes_name,
    _expected,
    _json_name,
    _steps,
    canonical_json,
    check_name,
    is_json_name,
)


@contextmanager
def transaction(connection: psycopg.Connection[Any]) -> Iterator[None]:
    """Use a savepoint, leaving even an initially idle connection uncommitted.

    psycopg's transaction context would commit on exit if it started the
    outer transaction. Explicitly begin that transaction for the caller.
    """
    if connection.info.transaction_status == TransactionStatus.IDLE:
        # A normal connection implicitly begins before executing a query;
        # sending BEGIN there would send it twice. Autocommit needs BEGIN.
        connection.execute("BEGIN" if connection.autocommit else "SELECT 1")
    with connection.transaction():
        yield


class _Actions:
    """Convenience verbs always go through the implementing store's apply."""

    def read(self, name: str, revision: str | None = None) -> Document:
        raise NotImplementedError

    def apply(
        self, changes: Iterable[Write | Delete | Restore]
    ) -> dict[str, str | None]:
        raise NotImplementedError

    def read_json(self, name: str) -> Any:
        return self.read(_json_name(name)).json

    def read_bytes(self, name: str) -> bytes:
        return cast(bytes, self.read(_bytes_name(name)).data)

    def write_json(self, name: str, value: Any, *, expect: Any) -> str:
        return cast(
            str, self.apply([Write(_json_name(name), value, expect=expect)])[name]
        )

    def write_bytes(self, name: str, data: bytes, *, expect: Any) -> str:
        return cast(
            str, self.apply([Write(_bytes_name(name), data, expect=expect)])[name]
        )

    def delete(self, name: str, *, expect: Any) -> None:
        self.apply([Delete(name, expect=expect)])

    def restore(self, name: str, revision: str, *, expect: Any) -> str:
        self.apply([Restore(name, revision, expect=expect)])
        return revision


class RecordStore(_Actions):
    """A document is a named core file whose blob key is its revision.

    The prefix is a private namespace of this store. A writer of a name
    waits for a writer of the same name and of any path above or below it,
    so the directory rule holds between concurrent writes; writers of
    other names do not wait. The connection belongs to the caller;
    apply leaves its outer transaction open, including on autocommit connections.
    """

    atomic = True
    history = True

    def __init__(
        self,
        connection: psycopg.Connection[Any],
        *,
        prefix: str,
        actor: str,
        root_of: Callable[[str], int | None] | None = None,
    ) -> None:
        self.connection = connection
        self.prefix = prefix
        self.actor = actor
        self.root_of = root_of

    def _file(self, name: str) -> str:
        return self.prefix + "/" + check_name(name)

    def names(self, prefix: str = "") -> list[str]:
        start = self.prefix + "/"
        return sorted(
            name[len(start) :]
            for name in file_names(self.connection, prefix=start + prefix)
        )

    def revision(self, name: str) -> str | None:
        row = self.connection.execute(
            "SELECT blob FROM core.record WHERE id = %s",
            (file_id(self.connection, name=self._file(name)),),
        ).fetchone()
        return None if row is None or row[0] is None else bytes(row[0]).hex()

    def versions(self, name: str) -> list[Version]:
        return [
            Version(None if blob is None else bytes(blob).hex(), at, by)
            for blob, at, by in file_versions(self.connection, name=self._file(name))
        ]

    def read(self, name: str, revision: str | None = None) -> Document:
        check_name(name)
        if revision is None:
            revision = self.revision(name)
        elif not any(state.revision == revision for state in self.versions(name)):
            raise DocumentMissing(name)
        if revision is None:
            raise DocumentMissing(name)
        row = self.connection.execute(
            "SELECT bytes FROM core.blob WHERE hash = %s", (bytes.fromhex(revision),)
        ).fetchone()
        if row is None or row[0] is None:
            raise DocumentMissing(name)
        return DirectoryStore._document(name, bytes(row[0]))

    def _lock(self, names: Iterable[str]) -> None:
        """Hold, to the end of the transaction, what the directory rule needs.

        Every written name is held alone and every path above it is held
        shared: a writer of ``a/b.json`` and a writer of a document ``a``
        or ``a/b.json/c`` wait for each other, so the rule is checked
        under the lock, while writers of different names under one path
        (two designs, two files of one design) do not wait. Keys are
        taken in one order, so two units cannot deadlock on them.
        """
        alone = set(names)
        shared = {above for name in alone for above in _above(name)} - alone
        for key in sorted(alone | shared):
            self.connection.execute(
                "SELECT pg_catalog.pg_advisory_xact_lock"
                + ("" if key in alone else "_shared")
                + "(pg_catalog.hashtextextended('precis.docstore:' || %s, 0))",
                (self.prefix + "/" + key,),
            )

    def _near(self, names: Iterable[str]) -> dict[str, str]:
        """The documents that are a written name, lie above one or below one."""
        there: dict[str, str] = {}
        for name in names:
            for candidate in (name, *_above(name)):
                if candidate not in there and self.revision(candidate) is not None:
                    there[candidate] = ""
            there.update(dict.fromkeys(self.names(name + "/"), ""))
        return there

    def apply(
        self, changes: Iterable[Write | Delete | Restore]
    ) -> dict[str, str | None]:
        steps = _steps(changes)
        if not steps:
            return {}
        made: dict[str, str | None] = {}
        with transaction(self.connection):
            self._lock(name for name, _, _ in steps)
            # Reuse the memory implementation's name/directory rule, fed
            # with the documents it can concern: no listing of the prefix.
            occupied = MemoryStore()
            occupied._docs = self._near(name for name, _, _ in steps)
            occupied._clear(steps)
            payloads: list[tuple[str, bytes]] = []
            for name, expect, content in steps:
                found = self.revision(name)
                if isinstance(content, Restore):
                    if not any(
                        v.revision == content.revision for v in self.versions(name)
                    ):
                        raise DocumentMissing(name)
                    made[name] = content.revision
                elif content is _REMOVE:
                    made[name] = None
                else:
                    data = (
                        canonical_json(content).encode("utf-8")
                        if is_json_name(name)
                        else content
                    )
                    payloads.append((name, data))
                _expected(name, expect, content, found)
            for name, data in payloads:
                key = blob_put(
                    self.connection,
                    bytes=data,
                    media="application/json"
                    if is_json_name(name)
                    else "application/octet-stream",
                )
                made[name] = bytes(key).hex()
            names = [name for name, _, _ in steps]
            roots = [self.root_of(name) if self.root_of else None for name in names]
            try:
                # All file writers run within one statement timestamp.
                # WITH ORDINALITY and ORDER BY preserve the input order.
                self.connection.execute(
                    "SELECT core._file_set(s.name, %s, s.blob, s.expect, s.unchecked, s.root) "
                    "FROM unnest(%s::text[], %s::bytea[], %s::bytea[], "
                    "%s::boolean[], %s::bigint[]) WITH ORDINALITY "
                    "AS s(name, blob, expect, unchecked, root, ord) ORDER BY s.ord",
                    (
                        self.actor,
                        [self._file(name) for name in names],
                        [
                            None
                            if made[name] is None
                            else bytes.fromhex(cast(str, made[name]))
                            for name in names
                        ],
                        [
                            None
                            if expect is ANY or expect is None
                            else bytes.fromhex(expect)
                            for _, expect, _ in steps
                        ],
                        [expect is ANY for _, expect, _ in steps],
                        roots,
                    ),
                ).fetchall()
            except psycopg.Error as error:
                if error.sqlstate != "PDC01":
                    raise
                for name, expect, _ in steps:
                    quoted = self._file(name).replace("\\", "\\\\").replace("'", "''")
                    if f"'{quoted}'" in (error.diag.message_primary or ""):
                        detail = error.diag.message_detail
                        raise RevisionConflict(
                            name, expect, None if detail == "none" else detail
                        ) from error
                raise
        return {name: made[name] for name, _, _ in steps}
