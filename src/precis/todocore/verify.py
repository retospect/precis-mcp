"""The deploy-time verifier's gripe reads and writes on core content.

``precis.cli.gripe``'s verify helpers and ``gripe_validate`` take these
branches while the gripe kind is on core: list a status cohort, read a
gripe's comments and tags, append a deduplicated note, and move a gripe
to a new STATUS with a comment. A move to a closing status runs
``gripe_close.cascade`` in the same transaction, as every core close does.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable
from datetime import datetime
from typing import Any

from mcp_dispatch_pg import Content, Record
from psycopg import Connection

from precis.todocore import comments, gripe_close, read, status, write

GRIPE_COMMENT = "gripe_comment"


def _all(content: Content, **filters: Any) -> list[Record]:
    """Every live record ``find`` returns for the filters, page by page."""
    found: list[Record] = []
    offset = 0
    while True:
        rows = content.find(limit=1000, offset=offset, mark=None, **filters)
        assert isinstance(rows, list)
        found.extend(rows)
        if len(rows) < 1000:
            return found
        offset += len(rows)


def status_rows(
    content: Content, statuses: Iterable[str], *, type: str = "gripe"
) -> list[tuple[int, str]]:
    """Live ``(id, status)`` rows of ``type`` at any of ``statuses``, by id."""
    rows: dict[int, str] = {}
    for value in dict.fromkeys(statuses):
        for row in _all(content, types=type, tags=[f"STATUS:{value}"]):
            rows.setdefault(row.id, value)
    return sorted(rows.items())


def comment_texts(content: Content, id: int, kind: str = GRIPE_COMMENT) -> list[str]:
    """The record's live comment texts in document order."""
    return [str(row.text or "") for row in comments.pieces(content, id, kind)]


def tag_names(content: Content, ids: Iterable[int]) -> dict[int, list[str]]:
    """``{id: tag names}`` for the live records among ``ids``."""
    return {id: list(row.tags) for id, row in read.live(content, ids).items()}


def is_live(content: Content, id: int, type: str = "gripe") -> bool:
    """Whether ``id`` is a live record of ``type``."""
    return id in read.live(content, [id], types=[type])


def note_once(connection: Connection[Any], id: int, text: str) -> str:
    """Append ``text`` as a gripe comment unless one already says it.

    Returns ``commented``, ``already had it`` or ``not found``.
    """
    with connection.transaction():
        content = read.reader(connection)
        # Lock refuses an unknown id: look first, then lock and look again.
        if not is_live(content, id):
            return "not found"
        content.lock([id], wait=True)
        if not is_live(content, id):
            return "not found"
        if text.strip() in {t.strip() for t in comment_texts(content, id)}:
            return "already had it"
        write.append_comment(content, id, text, kind="gripe")
    return "commented"


def comment_rows(
    content: Content, id: int, kind: str = GRIPE_COMMENT
) -> list[tuple[datetime, str]]:
    """``(created_at, text)`` of the record's live comments in document order."""
    return [
        (row.created_at, str(row.text or ""))
        for row in comments.pieces(content, id, kind)
    ]


def status_set_at(content: Content, id: int) -> datetime | None:
    """When the record's current STATUS tag was set, or None without one."""
    for tagging in content.tags(id, namespaces="STATUS"):
        return tagging.set_at
    return None


def move(
    connection: Connection[Any],
    id: int,
    text: str | Callable[[Content], str | None],
    to: str,
    *,
    only_from: Collection[str] | None = None,
) -> str:
    """Comment and set ``STATUS:<to>`` on one gripe, under its lock.

    With ``only_from``, a gripe whose status left those values since the
    caller listed it is skipped. ``text`` may be a function of the locked
    content: it re-reads what the comment claims, and None refuses the
    move. Returns ``moved``, ``not found``, ``not at status`` or
    ``refused``.
    """
    with connection.transaction():
        content = read.reader(connection)
        if not is_live(content, id):
            return "not found"
        content.lock([id], wait=True)
        row = read.live(content, [id], types=["gripe"]).get(id)
        if row is None:
            return "not found"
        if only_from is not None and status.status(row) not in only_from:
            return "not at status"
        if callable(text):
            composed = text(content)
            if composed is None:
                return "refused"
            text = composed
        wake = to == "open" and status.status(row) == "parked"
        write.append_comment(
            content,
            id,
            text,
            kind="gripe",
            meta={"unpark_notice": True} if wake else None,
        )
        write.put_status(content, id, to, connection=connection, event=False)
        if to != "parked" and isinstance(row.data, dict) and "until" in row.data:
            content.edit(id, data={"until": None})
        # Last: the cascade runs after every write of the close.
        if to in gripe_close.CLOSE_STATUSES:
            gripe_close.cascade(connection, id, to)
    return "moved"


def tagged_todos(
    content: Content, tag: str, key: str, value: Any, *, legacy: str | None = None
) -> list[Record]:
    """Live todos carrying ``tag`` whose metadata ``key`` equals ``value``.

    One tag-indexed ``find``. With ``legacy``, todos carrying that tag
    instead (minted before ``tag`` existed) are read too, so the caller can
    tag them. Newest first.
    """
    rows = {row.id: row for row in _all(content, types="todo", tags=[tag])}
    if legacy is not None:
        for row in _all(content, types="todo", tags=[legacy], without=[tag]):
            rows.setdefault(row.id, row)
    found = [row for row in rows.values() if read.value(row, key) == value]
    return sorted(found, key=lambda row: row.id, reverse=True)
