"""The ``auto_check`` pass's reads and flips on core content.

``precis.workers.auto_check`` takes these while the todo kind is on core;
the old branch stays there until the old layout is deleted. They replace
``todorows.queues.auto_check_todos`` and ``todorows.activity.open_auto_check_count``
(reads), and the pass's old ``add_tag`` / ``append_event`` /
``remove_child_failed_tags`` / ``remove_waiting_for`` / ``remove_auto_check``
writes.

``auto_check`` is a state key on core (``read.STATE_KEYS``, stored as
``core.auto_check``), so ``Content.find(where=...)``, which filters data keys
only, cannot select on it. The read pages the live todos without a terminal
STATUS (``without=``, ``mark=None``) and keeps those whose status is open
(``status_or_open``: a todo with no STATUS tag is open, as on the old layout)
and that carry a spec. That is a scan of every non-terminal todo per pass
(gr8887632) until Content can filter on state.

Each flip is one transaction under the todo's lock, and it re-reads the todo
under that lock: a leaf another actor closed, or whose spec was rewritten or
consumed, since the pass read it is left alone, because overwriting a closure
would lose its provenance and acting on a stale verdict would consume the
writer's new snooze. A flip to done or won't-do releases claim leases as the
tag door does. Events carry the old source ``auto-check`` as their
actor. ``core.event_put`` refuses an actor not in ``core.actor``; production
has ``auto-check`` registered (the copy registered every old event source),
and tests must insert it. The shared ``write.append_event`` hard-codes
``plan_dispatch``, so the event is put here.
"""

from __future__ import annotations

import random
from collections.abc import Collection
from typing import Any

from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.event import event_put
from psycopg import Connection

from precis.todocore import read, status, write

#: The old event source, now the actor of the pass's events.
EVENT_ACTOR = "auto-check"

_PAGE = 1000


def _spec(row: Record) -> dict[str, Any] | None:
    found = read.value(row, "auto_check")
    return found if isinstance(found, dict) else None


def candidates(
    content: Content, *, statuses: Collection[str], limit: int
) -> tuple[list[tuple[int, dict[str, Any]]], int]:
    """``(sample, total)``: up to ``limit`` open todos with a spec, and how many there are.

    The sample is random, not by id: a stable order over an oversized set
    starves the leaves that never resolve at its head (see the old read's
    docstring in ``workers.auto_check``).
    """
    found: dict[int, dict[str, Any]] = {}
    # A todo with no STATUS tag is open (``status_or_open``), so the read is
    # by exclusion: every live todo except the terminal ones, then the status
    # test in Python.
    from precis.content.kinds.todo import TodoHandler

    closed = [f"STATUS:{s}" for s in TodoHandler.terminal_statuses if s not in statuses]
    offset = 0
    while True:
        rows = content.find(
            types="todo", without=closed, limit=_PAGE, offset=offset, mark=None
        )
        assert isinstance(rows, list)
        for row in rows:
            spec = _spec(row)
            if spec is not None and status.status_or_open(row) in statuses:
                found[row.id] = dict(spec)
        if len(rows) < _PAGE:
            break
        offset += len(rows)
    ids = random.sample(sorted(found), min(limit, len(found)))
    return [(id, found[id]) for id in ids], len(found)


def _locked(
    connection: Connection[Any],
    id: int,
    spec: dict[str, Any],
    statuses: Collection[str],
) -> tuple[Content, Record] | None:
    """The reader and the todo, locked, if it is still the leaf the pass read.

    Still live, still open, and carrying exactly the ``spec`` the pass
    sampled: a spec rewritten since (a snooze rescheduled, an evaluator
    swapped) belongs to its writer, and acting on the old verdict would
    consume or park the new one.
    """
    content = read.reader(connection)
    if read.live(content, [id], types=["todo"]).get(id) is None:
        return None
    content.lock([id], wait=True)
    row = read.live(content, [id], types=["todo"]).get(id)
    if row is None or _spec(row) != spec:
        return None
    if status.status_or_open(row) not in statuses:
        return None
    return content, row


def _is_child_failed(name: str) -> bool:
    """The failed-child hold: the copy's ``child-failed`` or a native
    ``child-failed:<job>``, but not a different tag that shares the prefix."""
    return name == "child-failed" or name.startswith("child-failed:")


def _release_claims(content: Content, row: Record, to: str) -> None:
    """Drop the claim leases when the flip closes the todo, as the tag door does.

    The kind's declared rule (``TodoHandler.release_statuses`` and
    ``release_namespaces``): done and won't-do release, auto-timeout does not.
    """
    from precis.content.kinds.todo import TodoHandler

    if to not in TodoHandler.release_statuses:
        return
    names = [
        name
        for name in row.tags
        if any(name.startswith(f"{ns}:") for ns in TodoHandler.release_namespaces)
    ]
    if names:
        content.tag(row.id, remove=names)


def flip(
    connection: Connection[Any],
    id: int,
    *,
    spec: dict[str, Any],
    to: str,
    event: str,
    statuses: Collection[str],
    clear_child_failed: bool = False,
) -> int | None:
    """Set ``STATUS:<to>`` and put ``event`` in one transaction.

    With ``clear_child_failed`` every ``child-failed`` and
    ``child-failed:<job>`` hold goes in the same transaction (gr202263). Returns the number of holds removed, or
    None when the todo is no longer the open leaf with ``spec`` the pass read
    and nothing was written.
    """
    with connection.transaction():
        locked = _locked(connection, id, spec, statuses)
        if locked is None:
            return None
        content, row = locked
        write.put_status(content, id, to, connection=connection, event=False)
        _release_claims(content, row, to)
        removed = 0
        if clear_child_failed:
            holds = [t for t in row.tags if _is_child_failed(t)]
            if holds:
                content.tag(id, remove=holds)
            removed = len(holds)
        event_put(connection, record=id, actor=EVENT_ACTOR, event=event)
    return removed


def wake(
    connection: Connection[Any],
    id: int,
    *,
    spec: dict[str, Any],
    statuses: Collection[str],
) -> bool:
    """Resolve to open instead of done (``on_resolve='open'``), in one transaction.

    STATUS open, the ``waiting-for:*`` park tags dropped and the spec consumed
    so the wake fires once. Ask-user, halt and child-failed parks stay.
    Returns False when the todo is no longer the open leaf with ``spec`` the
    pass read.
    """
    with connection.transaction():
        locked = _locked(connection, id, spec, statuses)
        if locked is None:
            return False
        content, row = locked
        write.put_status(content, id, "open", connection=connection, event=False)
        parks = [t for t in row.tags if t.startswith("waiting-for:")]
        if parks:
            content.tag(id, remove=parks)
        write.stamp(content, id, {"auto_check": None}, allow_remove=True)
        event_put(connection, record=id, actor=EVENT_ACTOR, event="auto-woken")
    return True
