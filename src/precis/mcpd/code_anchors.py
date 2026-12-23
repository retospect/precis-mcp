"""Optional code observations for a mounted local navigator.

Only explicit note links write. The note handler lends the transaction and
applies its own gates. A record and its immutable code observation are created
together, using the handle as a stable cross-machine name.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from mcp_dispatch import DispatchError
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.anchor import anchor_code
from mcp_dispatch_pg.registry import link_type_put, type_put

from precis.content import gate
from precis.content.handler import ContentHandler
from precis.errors import PrecisError

_EDGE = "points-to-code"
_TYPE = "code_anchor"


@dataclass(frozen=True)
class Saved:
    fingerprint: str
    path: str
    signature: str | None
    notes: tuple[str, ...]


def _lookup(api: Content, handle: str) -> Record | None:
    rows = api.get(f"codenav:{handle}", follow=False)
    if not rows:
        return None
    row = rows[0]
    if (
        row.type != _TYPE
        or row.retired_at is not None
        or not isinstance(row.data, dict)
    ):
        raise DispatchError(
            "Conflict", "Unavailable anchor", hint="use a different address"
        )
    return row


@contextmanager
def _transaction(door: ContentHandler) -> Iterator[Content]:
    try:
        with door._request() as api:
            yield api
    except PrecisError as exc:
        raise DispatchError(
            type(exc).__name__,
            exc.cause,
            hint=exc.next if isinstance(exc.next, str) else "check the note",
        ) from exc


@dataclass(frozen=True)
class CodeAnchors:
    doors: dict[str, ContentHandler]
    writable: bool

    def anchor(self, handle: str) -> Saved | None:
        door = next(iter(self.doors.values()))
        with _transaction(door) as api:
            row = _lookup(api, handle)
            if row is None:
                return None
            edges = api.links(row.id, incoming=True, types=_EDGE)
            peers = [edge.dst for edge in edges if edge.dst is not None]
            who = door._principal()
            notes = tuple(
                note.handle
                for note in api.get(peers, follow=False)
                if note.type in self.doors
                and note.retired_at is None
                and who.admits(note.type, note.id)
                and gate.nameable(who, note, content=api)
            )
            if not notes:
                return None
            data = row.data
            assert isinstance(data, dict)
            fingerprint, path, signature = (
                data.get("fingerprint"),
                data.get("path"),
                data.get("signature"),
            )
            if not (
                isinstance(fingerprint, str)
                and isinstance(path, str)
                and isinstance(signature, str | None)
            ):
                raise DispatchError(
                    "Conflict",
                    "Incomplete code observation",
                    hint="check the saved note link",
                )
            return Saved(fingerprint, path, signature, notes)

    def link(self, observation: Any, target: str) -> str:
        from precis.mcpd.verbcall import kind_of_handle

        door = self.doors.get(kind_of_handle(target) or "")
        if door is None or not self.writable:
            raise DispatchError(
                "Denied",
                "A writable note or task is required",
                hint="choose a note you may link",
            )
        with _transaction(door) as api:
            who = door._principal()
            if who.read_only or not who.owner or who.credential is not None:
                raise DispatchError(
                    "Denied",
                    "A writable owner session is required",
                    hint="ask the note owner",
                )
            record, _ = door._resolve(target)
            gate.check_write(
                who, gate.Write("link", subjects=(record,)), door=door, content=api
            )
            door._advisory_lock("codenav:" + observation.handle)
            row = _lookup(api, observation.handle)
            if row is None:
                row = _observe(door, api, observation)
            if (
                not isinstance(row.data, dict)
                or row.data.get("fingerprint") != observation.fingerprint
            ):
                raise DispatchError(
                    "Conflict",
                    "The recorded symbol changed",
                    hint="read the current symbol before choosing another address",
                )
            api.ensure_link(record.id, row.id, _EDGE)
            return (
                f"{record.handle} → {observation.handle}@{observation.fingerprint[:8]}"
            )


def _observe(door: ContentHandler, api: Content, observation: Any) -> Record:
    conn = door._connection.get()
    assert conn is not None
    type_put(conn, slug=_TYPE, code="nvc", module="codenav")
    link_type_put(conn, slug=_EDGE, dst_types=[_TYPE])
    anchor = anchor_code(
        conn,
        repo=observation.repo,
        symbol_path=observation.handle,
        line_start=observation.line_start,
        line_end=observation.line_end,
        quote=observation.quote,
        fingerprint=observation.fingerprint,
    )
    return api.put(
        _TYPE,
        title=observation.handle,
        data={
            "anchor": anchor,
            "fingerprint": observation.fingerprint,
            "path": observation.path,
            "signature": observation.signature,
        },
        names=[("codenav", observation.handle)],
    )
