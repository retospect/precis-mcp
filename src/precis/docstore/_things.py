"""Design descriptions and their stable, identity-sensitive record numbers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import psycopg
from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.record import edit, put, restore, retire
from mcp_dispatch_store import Document

from ._record import transaction

_META = "_docstore"


@dataclass(frozen=True)
class Described:
    """The title, searchable text, small facts and lifetime identity of a design."""

    title: str
    text: str
    data: Mapping[str, Any]
    identity: str | None = None


@runtime_checkable
class Namespace(Protocol):
    """A kind supplies the ownership and description of its document names."""

    name: str

    def design_of(self, name: str) -> str | None:
        """Return the design slug, or None for a document of no design."""
        ...

    def describe(
        self, slug: str, read: Callable[[str], Document | None]
    ) -> Described | None:
        """Describe the state after a unit; None means the design is gone."""
        ...


class RecordThings:
    """Design aliases on core records; metadata lives beside plugin facts.

    ``_docstore`` is reserved in data for identity and placeholder state.
    The alias lock is the core alias writer's own lock, so concurrent first
    descriptions cannot create an orphan thing. All changes remain in the
    caller's transaction.

    A retired thing is revived by a put only for the identity kept on it;
    identity None is never revived by a put.
    """

    def __init__(
        self, connection: psycopg.Connection[Any], *, type: str, actor: str
    ) -> None:
        self.connection, self.type, self.actor = connection, type, actor
        self.scheme = f"design.{type}"
        self._rehome: Callable[[int], None] | None = None

    def thing(self, slug: str) -> int | None:
        row = self.connection.execute(
            "SELECT a.record FROM core.alias AS a JOIN core.record AS r ON r.id = a.record "
            "WHERE a.scheme = %s AND a.value = %s AND r.type = %s AND NOT r.version",
            (self.scheme, slug, self.type),
        ).fetchone()
        return None if row is None else int(row[0])

    def slug_of(self, number: int) -> str | None:
        row = self.connection.execute(
            "SELECT a.value FROM core.alias AS a JOIN core.record AS r ON r.id = a.record "
            "WHERE a.scheme = %s AND a.record = %s AND r.type = %s AND NOT r.version",
            (self.scheme, number, self.type),
        ).fetchone()
        return None if row is None else str(row[0])

    def _lock(self, slug: str) -> None:
        self.connection.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
            (f"core.alias:{self.scheme}:{slug}",),
        )

    def _current(self, slug: str) -> tuple[Any, ...] | None:
        return self.connection.execute(
            "SELECT r.id, r.data, r.retired_at FROM core.alias AS a "
            "JOIN core.record AS r ON r.id = a.record "
            "WHERE a.scheme = %s AND a.value = %s AND r.type = %s "
            "AND NOT r.version FOR UPDATE OF r",
            (self.scheme, slug, self.type),
        ).fetchone()

    def _reserve(self, slug: str) -> int:
        """Ensure a live container before a design's first file is written."""
        self._lock(slug)
        old = self._current(slug)
        if old is not None:
            meta = (old[1] or {}).get(_META, {})
            if old[2] is None:
                return int(old[0])
            if meta.get("identity") is not None and not meta.get("placeholder", False):
                restore(self.connection, ids=[old[0]], actor=self.actor)
                return int(old[0])
        number = put(
            self.connection,
            type=self.type,
            actor=self.actor,
            title=slug,
            data={_META: {"identity": None, "placeholder": True}},
        )
        alias_put(
            self.connection,
            scheme=self.scheme,
            value=slug,
            record=number,
            actor=self.actor,
            move=old is not None,
        )
        return number

    def keep(self, slug: str, described: Described) -> int:
        with transaction(self.connection):
            return self._keep(slug, described, self._rehome)

    @contextmanager
    def _moving(self, rehome: Callable[[int], None]) -> Iterator[None]:
        previous = self._rehome
        self._rehome = rehome
        try:
            yield
        finally:
            self._rehome = previous

    def _keep(
        self,
        slug: str,
        described: Described,
        rehome: Callable[[int], None] | None = None,
    ) -> int:
        if _META in described.data:
            raise ValueError(
                "Rename the plugin data key '_docstore'; the document store reserves it"
            )
        self._lock(slug)
        old = self._current(slug)
        meta = {} if old is None else (old[1] or {}).get(_META, {})
        same = old is not None and (
            meta.get("placeholder", False) or meta.get("identity") == described.identity
        )
        if old is not None and old[2] is not None:
            same = (
                not meta.get("placeholder", False)
                and described.identity is not None
                and meta.get("identity") == described.identity
            )
        data = dict(described.data)
        data[_META] = {"identity": described.identity}
        if same:
            assert old is not None
            number = int(old[0])
            if old[2] is not None:
                restore(self.connection, ids=[number], actor=self.actor)
            edit(
                self.connection,
                id=number,
                actor=self.actor,
                title=described.title,
                text=described.text,
                data=data,
            )
            if rehome is not None:
                rehome(number)
        else:
            number = put(
                self.connection,
                type=self.type,
                actor=self.actor,
                title=described.title,
                text=described.text,
                data=data,
            )
            alias_put(
                self.connection,
                scheme=self.scheme,
                value=slug,
                record=number,
                actor=self.actor,
                move=old is not None,
            )
            if rehome is not None:
                rehome(number)
            if old is not None and old[2] is None:
                retire(self.connection, ids=[old[0]], actor=self.actor)
        return number

    def drop(self, slug: str) -> None:
        with transaction(self.connection):
            self._lock(slug)
            old = self._current(slug)
            if old is not None and old[2] is None:
                retire(self.connection, ids=[old[0]], actor=self.actor)
