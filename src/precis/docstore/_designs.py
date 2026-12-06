"""One rollback boundary around documents and the records they describe."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial

from mcp_dispatch_pg.record import move
from mcp_dispatch_store import (
    Delete,
    Document,
    DocumentMissing,
    Restore,
    Version,
    Write,
    prepare_changes,
)

from ._record import RecordStore, _Actions, transaction
from ._things import Namespace, RecordThings


class DesignDocuments(_Actions):
    """Documents and design numbers on records sharing one connection and savepoint."""

    def __init__(
        self, documents: RecordStore, namespace: Namespace, things: RecordThings
    ) -> None:
        if not isinstance(documents, RecordStore):
            raise TypeError("DesignDocuments requires a RecordStore.")
        if (
            not isinstance(things, RecordThings)
            or things.connection is not documents.connection
        ):
            raise ValueError(
                "Give RecordStore a RecordThings keeper on the same connection"
            )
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
        prepare_changes(changes)
        touched = list(
            dict.fromkeys(
                slug
                for change in changes
                if (slug := self.namespace.design_of(change.name)) is not None
            )
        )
        if not changes:
            return {}
        documents = self.documents
        with transaction(documents.connection):
            documents._lock(change.name for change in changes)
            roots: dict[str | None, int | None] = {
                slug: self.things._reserve(slug) for slug in touched
            }
            previous = documents.root_of
            documents.root_of = lambda name: roots.get(self.namespace.design_of(name))
            try:
                made = documents.apply(changes)
            finally:
                documents.root_of = previous
            for slug in touched:
                described = self.namespace.describe(slug, self._read)
                if described is None:
                    self.things.drop(slug)
                else:
                    with self.things._moving(partial(self._rehome, documents, slug)):
                        self.things.keep(slug, described)
            return made
