"""The factory's writes on core content, each under the lock of its record.

A read-modify-write moves here together with its read: the record is locked
with ``Content.lock(wait=True)`` in the caller's transaction, read with
``get``, and written. The old write stays as the caller's else branch while
the kind is off core.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from mcp_dispatch_pg import Content
from mcp_dispatch_pg.event import event_put
from psycopg import Connection

from precis.errors import BadInput
from precis.principal import worker_comment_meta
from precis.todocore import read

#: The done receipt's actor: the old event source. The copy registered every
#: old event source as a core actor.
EVENT_ACTOR = "plan_dispatch"


def open_tag_name(value: str) -> str:
    """The copy's name for an old OPEN tag, including failed-child holds."""
    return "child-failed" if value.startswith("child-failed:") else value


def append_event(
    connection: Connection[Any],
    id: int,
    event: str,
    *,
    payload: Any = None,
) -> None:
    """Append a tick event using the same actor as its done receipts."""
    event_put(connection, record=id, actor=EVENT_ACTOR, event=event, payload=payload)


def stamp(
    content: Content,
    id: int,
    values: dict[str, Any],
    *,
    allow_remove: bool = False,
) -> None:
    """Merge metadata with the copy's data/state split.

    Null values remove keys on core. Callers clearing transient markers can
    opt into that difference; mints refuse a present JSON null by default.
    The caller owns the transaction covering data and state writes.
    """
    if not allow_remove and any(value is None for value in values.values()):
        raise BadInput(
            "plan mint: null metadata stamps are not on core yet",
            next="omit null stamp keys; Content uses null to remove a key",
        )
    data = {key: value for key, value in values.items() if key not in read.STATE_KEYS}
    if data:
        content.edit(id, data=data)
    for key, value in values.items():
        if key in read.STATE_KEYS:
            content.state(id, read.STATE_KEYS[key], value)


def put_status(
    content: Content,
    id: int,
    status: str,
    *,
    connection: Connection[Any],
    settled: bool = False,
    event: bool = True,
) -> None:
    """Set exclusive STATUS and its optional done receipt in one transaction.

    The caller supplies the same connection Content borrows. Core's event
    actor carries the old event source; event name and payload are unchanged.
    """
    with connection.transaction():
        content.tag(id, add=[f"STATUS:{status}"])
        if status == "done" and event:
            append_event(
                connection,
                id,
                "status:done",
                payload={"subtree_settled": True} if settled else None,
            )


def append_comment(
    content: Content,
    id: int,
    text: str,
    *,
    kind: str = "todo",
    meta: dict[str, Any] | None = None,
) -> int:
    """Append a worker-attributed comment piece matching its owning kind."""
    if kind not in {"todo", "gripe"}:
        raise RuntimeError("append_comment: target kind is not on core yet")
    data: dict[str, Any] = {**(meta or {}), **worker_comment_meta()}
    return content.put(f"{kind}_comment", under=id, text=text, data=data).id


def mint_ask(
    content: Content,
    *,
    title: str,
    text: str,
    parent_id: int | None,
    meta: dict[str, Any],
    tags: Sequence[str],
    links: Sequence[tuple[str, int]] = (),
) -> int:
    """Mint an ask, its state and outgoing edges in the caller's transaction.

    Tree placement replaces the old plan membership tag. Metadata is split
    before the put so creation and subsequent state writes agree with mints.
    """
    if any(value is None for value in meta.values()):
        raise RuntimeError("mint_ask: null metadata is not on core yet")
    row = content.put(
        "todo",
        title=title,
        text=text,
        parent=parent_id,
        data={key: value for key, value in meta.items() if key not in read.STATE_KEYS},
        tags=[open_tag_name(tag) for tag in tags if not tag.startswith("plan:")],
    )
    stamp(
        content,
        row.id,
        {key: value for key, value in meta.items() if key in read.STATE_KEYS},
    )
    for relation, target in links:
        content.link(row.id, relation, target)
    return row.id


def burn_attempt(connection: Connection[Any], id: int) -> int:
    """Count one more burned run attempt on the todo; return the new count.

    Locks the todo for the transaction ``connection`` is in, or for a short
    one of its own when ``connection`` is idle.
    """
    with connection.transaction():
        content = read.reader(connection)
        content.lock([id], wait=True)
        row = read.one(content, id)
        attempt = (0 if row is None else read.attempt(row) or 0) + 1
        content.state(id, read.ATTEMPT_KEY, attempt)
    return attempt
