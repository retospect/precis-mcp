"""Plan events → the quest logbook (gr548800).

The events that matter on a plan — the root opened or paused, a node
parked at its retry cap, a slice landed, an ask raised — append one-line
``quest_log`` entries on the quest above the plan root, through the same
store path ``put(kind='quest', id=N, text=…)`` uses
(:func:`precis.quest.logbook.append_entry`, ``by='system'``). "Above" is
resolved the way the asks view resolves it: the parent chain up from the
plan root, first ``serves`` link to a quest
(:func:`precis.todo.asks_view.quest_of`).

A plan with no quest above its root writes nothing (the logbook is a
quest feature). An append failure must never break the write path it
annotates — callers get ``None`` and a warning, not an exception.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from precis.quest.logbook import MEASURED_BY, append_entry
from precis.todocore import plan as todocore_plan
from precis.todocore import read as todocore_read
from precis.todorows import tree as treerow

if TYPE_CHECKING:
    from precis.store import Store

log = logging.getLogger(__name__)


def plan_root_of(store: Store, todo_id: int) -> int | None:
    """The plan root ``todo_id`` sits inside: the nearest ancestor (or the
    todo itself) carrying an open ``plan:<id>`` tag — the tag value is the
    root. ``None`` for a todo outside every plan."""
    with store.pool.connection() as conn:
        if todocore_read.on_core("todo"):
            return todocore_plan.plan_root(todocore_read.reader(conn), todo_id)
        row = treerow.nearest_plan_tag(conn, ref_id=todo_id, max_depth=20)
    if row is None:
        return None
    tail = str(row[0])[5:]
    return int(tail) if tail.isdigit() else None


def log_plan_event(
    store: Store,
    node_id: int,
    event: str,
    *,
    entry_type: str = "note",
    root: int | None = None,
) -> int | None:
    """Append ``plan td<root>: <event>`` (one line) on the quest above the
    plan root ``node_id`` sits under (``root`` skips the lookup when the
    caller already knows it). Returns the 1-based entry number, or
    ``None`` when there is no plan or no quest above it, or the append
    failed."""
    if todocore_read.on_core("todo"):
        from precis.plans.templates import _check_core_logbook

        with store.pool.connection() as conn:
            _check_core_logbook(todocore_read.reader(conn), root or node_id)
        return None
    try:
        if root is None:
            root = plan_root_of(store, node_id)
        if root is None:
            return None
        from precis.todo.asks_view import quest_of

        quest_id = quest_of(store, root)
        if quest_id is None:
            return None
        return append_entry(
            store,
            quest_id,
            text=f"plan td{root}: {event}",
            entry_type=entry_type,
            by=MEASURED_BY,
        )
    except Exception:  # an annotation never breaks the write it records
        log.warning("plans.logbook: entry for plan td%s failed", root, exc_info=True)
        return None


def first_line(text: Any, cap: int = 80) -> str:
    """The one-line display stub of a todo title for an entry text."""
    line = str(text or "").split("\n", 1)[0].strip()
    return line if len(line) <= cap else line[: cap - 1].rstrip() + "…"


__all__ = ["first_line", "log_plan_event", "plan_root_of"]
