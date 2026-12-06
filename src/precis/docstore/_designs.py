"""One rollback boundary around documents and the records they describe."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

from mcp_dispatch_pg.record import move

from ._documents import (
    Delete,
    DirectoryStore,
    Document,
    DocumentMissing,
    DocumentStore,
    MemoryStore,
    Restore,
    Version,
    Write,
    _steps,
)
from ._record import RecordStore, _Actions, transaction
from ._things import MemoryThings, Namespace, RecordThings, _Keeper


@contextmanager
def _memory_unit(store: MemoryStore) -> Iterator[None]:
    with store._lock:
        before = (
            store._docs.copy(),
            store._content.copy(),
            {name: versions.copy() for name, versions in store._versions.items()},
        )
        try:
            yield
        except BaseException:
            store._docs, store._content, store._versions = before
            raise


class _LockedDirectory(DirectoryStore):
    """The enclosing unit holds the original store's directory lock."""

    @contextmanager
    def _locked(self) -> Iterator[None]:
        yield


@contextmanager
def _directory_unit(
    store: DirectoryStore, changes: list[Write | Delete | Restore]
) -> Iterator[DirectoryStore]:
    # Keep the lock across both apply and describe. A second flock opened
    # by DirectoryStore.apply would wait on our own lock, hence this view.
    with store._locked():
        view = _LockedDirectory(store.root)
        view._clear(_steps(changes), {c.name: view._path(c.name) for c in changes})
        before: dict[Path, tuple[bytes, os.stat_result, str | None] | None] = {}
        for change in changes:
            path = store._path(change.name)
            if path.is_file():
                before[path] = (
                    path.read_bytes(),
                    path.stat(),
                    os.readlink(path) if path.is_symlink() else None,
                )
            elif not path.is_dir():
                before[path] = None
        try:
            yield view
        except BaseException:
            for path, state in reversed(list(before.items())):
                if state is None:
                    if path.is_file() or path.is_symlink():
                        store._remove(path)
                    continue
                data, stat, link = state
                if link is not None:
                    path.unlink(missing_ok=True)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.symlink_to(link)
                else:
                    store._replace(path, data)
                os.chmod(path, stat.st_mode)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            raise


class DesignDocuments(_Actions):
    """Documents whose successful units also keep the descriptions of designs.

    Memory stores are snapshotted under their lock; directory stores keep
    byte backups under their lock (crash atomicity remains false). Core
    documents and things must share one connection and one savepoint.
    Other stores and keepers must offer a ``transaction()`` context manager
    that rolls back on exceptions: DocumentStore alone cannot express this.
    """

    def __init__(
        self, documents: DocumentStore, namespace: Namespace, things: _Keeper
    ) -> None:
        if isinstance(documents, RecordStore):
            if (
                not isinstance(things, RecordThings)
                or things.connection is not documents.connection
            ):
                raise ValueError(
                    "Give RecordStore a RecordThings keeper on the same connection"
                )
        elif isinstance(things, RecordThings):
            raise ValueError("Give RecordThings a RecordStore on the same connection")
        self.documents, self.namespace, self.things = documents, namespace, things
        self.atomic = documents.atomic
        self.history = documents.history

    def names(self, prefix: str = "") -> list[str]:
        return self.documents.names(prefix)

    def revision(self, name: str) -> str | None:
        return self.documents.revision(name)

    def versions(self, name: str) -> list[Version]:
        return self.documents.versions(name)

    def read(self, name: str, revision: str | None = None) -> Document:
        return self.documents.read(name, revision)

    def thing(self, slug: str) -> int | None:
        return self.things.thing(slug)

    def slug_of(self, number: int) -> str | None:
        return self.things.slug_of(number)

    def _read(self, name: str) -> Document | None:
        try:
            return self.read(name)
        except DocumentMissing:
            return None

    @contextmanager
    def _unit(self, changes: list[Write | Delete | Restore]) -> Iterator[DocumentStore]:
        with ExitStack() as stack:
            documents = self.documents
            if isinstance(documents, RecordStore):
                stack.enter_context(transaction(documents.connection))
                documents._lock(change.name for change in changes)
            elif isinstance(documents, MemoryStore):
                stack.enter_context(_memory_unit(documents))
            elif isinstance(documents, DirectoryStore):
                documents = stack.enter_context(_directory_unit(documents, changes))
            else:
                unit = getattr(documents, "transaction", None)
                if not callable(unit):
                    raise TypeError(
                        "Give the document store a rollback-capable transaction() context manager"
                    )
                stack.enter_context(unit())
            if isinstance(self.things, MemoryThings):
                stack.enter_context(self.things.transaction())
            elif not isinstance(self.things, RecordThings):
                unit = getattr(self.things, "transaction", None)
                if not callable(unit):
                    raise TypeError(
                        "Give the things keeper a rollback-capable transaction() context manager"
                    )
                stack.enter_context(unit())
            yield documents

    def _rehome(self, documents: RecordStore, slug: str, number: int) -> None:
        start = documents.prefix + "/"
        # Include removed names too. Their current rows must have the right
        # container when a future restore makes their content live again.
        files = documents.connection.execute(
            "SELECT value, record FROM core.alias WHERE scheme = 'file' "
            "AND pg_catalog.starts_with(value, %s) ORDER BY value",
            (start,),
        ).fetchall()
        for name, file in files:
            if self.namespace.design_of(name[len(start) :]) == slug:
                move(
                    documents.connection,
                    id=file,
                    actor=documents.actor,
                    root=number,
                    clear=["parent"],
                )

    def apply(
        self, changes: Iterable[Write | Delete | Restore]
    ) -> dict[str, str | None]:
        changes = list(changes)
        _steps(changes)
        touched = list(
            dict.fromkeys(
                slug
                for change in changes
                if (slug := self.namespace.design_of(change.name)) is not None
            )
        )
        if not changes:
            return {}
        with self._unit(changes) as documents:
            if isinstance(documents, RecordStore):
                assert isinstance(self.things, RecordThings)
                roots: dict[str | None, int | None] = {
                    slug: self.things._reserve(slug) for slug in touched
                }
                previous = documents.root_of
                documents.root_of = lambda name: roots.get(
                    self.namespace.design_of(name)
                )
                try:
                    made = documents.apply(changes)
                finally:
                    documents.root_of = previous
            else:
                made = documents.apply(changes)
            for slug in touched:
                described = self.namespace.describe(slug, self._read)
                if described is None:
                    self.things.drop(slug)
                elif isinstance(documents, RecordStore):
                    assert isinstance(self.things, RecordThings)
                    with self.things._moving(partial(self._rehome, documents, slug)):
                        self.things.keep(slug, described)
                else:
                    self.things.keep(slug, described)
            return made
