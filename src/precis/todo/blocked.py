"""Open ``blocked-by`` targets, shared by the todo and gripe board rows.

gr656970: a ``blocked-by`` edge sequences work across kinds — a todo or
gripe carrying a target whose STATUS is outside
:data:`BLOCKER_TERMINAL_STATUSES` (the union across the todo / gripe /
quest vocabularies, gr520237) is held back from dispatch and named as
blocked on every surface. One query serves both row builders so the
work board and the blocked view cannot drift on the terminal policy.

``kind`` names the queried sources and selects their read gate; callers
split mixed kinds before reading. Core uses the worker reader without a
viewer fence during this migration step.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from precis.store._secret_scope import link_fence
from precis.todo import BLOCKER_TERMINAL_STATUSES, blocker_terminal_sql
from precis.todocore import links as todocore_links
from precis.todocore import read as todocore_read
from precis.todorows import status as todorow_status
from precis.todorows import tree as todorow_tree

if TYPE_CHECKING:
    from psycopg import Connection

    from precis.store import Store


def open_blocked_by(
    store: Store,
    ref_ids: list[int],
    *,
    conn: Connection | None = None,
    kind: str = "todo",
) -> dict[int, tuple[tuple[str, int], ...]]:
    """``{src_id: ((target_kind, target_id), …)}`` of live ``blocked-by``
    targets per source ref, target id order; an empty map for no ids."""
    if not ref_ids:
        return {}
    if conn is None:
        with store.pool.connection() as read_conn:
            return open_blocked_by(store, ref_ids, conn=read_conn, kind=kind)
    if todocore_read.on_core(kind):
        rows = [
            (edge.src, row.type, row.id)
            for edge, row in todocore_links.blockers(
                todocore_read.reader(conn), ref_ids, outside=BLOCKER_TERMINAL_STATUSES
            )
            if row is not None
        ]
    else:
        rows = todorow_tree.open_blocker_targets(
            conn,
            open_blocker_sql=_open_blocker_predicate(),
            link_visibility_sql=link_fence(path="work_view"),
            ref_ids=list(ref_ids),
        )
    grouped: dict[int, list[tuple[str, int]]] = {}
    for src, kind, dst in rows:
        grouped.setdefault(int(src), []).append((str(kind), int(dst)))
    return {src: tuple(targets) for src, targets in grouped.items()}


def _open_blocker_predicate() -> str:
    return todorow_status.open_blocker_sql(blocker_terminal_sql=blocker_terminal_sql())


def dispatch_blocked_by(
    store: Store,
    ref_ids: list[int],
    *,
    conn: Connection | None = None,
    kind: str = "todo",
) -> set[int]:
    """Check dispatch eligibility against all open dependencies.

    Dispatch returns only the supplied source ids. A private target must
    still hold its dependent work, even when the board cannot name it.
    """
    if not ref_ids:
        return set()
    if conn is None:
        with store.pool.connection() as read_conn:
            return dispatch_blocked_by(store, ref_ids, conn=read_conn, kind=kind)
    if todocore_read.on_core(kind):
        return {
            edge.src
            for edge, _ in todocore_links.blockers(
                todocore_read.reader(conn), ref_ids, outside=BLOCKER_TERMINAL_STATUSES
            )
        }
    rows = todorow_tree.sources_with_open_blockers(
        conn, open_blocker_sql=_open_blocker_predicate(), ref_ids=ref_ids
    )
    return {int(row[0]) for row in rows}


def undone_blocked_by(
    store: Store,
    ref_ids: list[int],
    *,
    conn: Connection | None = None,
    kind: str = "todo",
) -> set[int]:
    """The subset of ``ref_ids`` with a ``blocked-by`` target that is not
    finished — retired, dropped (a blocker-terminal status short of
    ``done``) or simply not done yet — where :func:`open_blocked_by` reads
    only the still-open ones.

    The strict read a sequenced split part (``meta.todo_split_part``)
    uses: only a live ``STATUS:done`` predecessor releases the next part;
    a ``won't-do``, ``auto-timeout`` or retired one holds it forever."""
    if not ref_ids:
        return set()
    if conn is None:
        with store.pool.connection() as read_conn:
            return undone_blocked_by(store, ref_ids, conn=read_conn, kind=kind)
    if todocore_read.on_core(kind):
        return todocore_links.undone_sources(todocore_read.reader(conn), ref_ids)
    rows = todorow_tree.sources_with_undone_blockers(conn, ref_ids=list(ref_ids))
    return {int(r[0]) for r in rows}


__all__ = ["dispatch_blocked_by", "open_blocked_by", "undone_blocked_by"]
