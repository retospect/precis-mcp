"""The minter's reads and writes on core: candidates, their class, the parent lock.

The old pass (``precis.workers.dispatch``) finds candidates with one statement
on the old tables and locks the parent ``FOR UPDATE`` on ``refs``. On core the
pass serves one class of parent, :data:`ZERO_LLM`: a todo whose ``executor``
is a lane that bills no model call, with no ``llm_tier``. That is the tick a
recurring watch spawns for ``graph_garden``, ``gripe_validate``, ``ci_watch``,
``autocatpath_aggregate`` or the ``plan_dispatch`` tick itself; nothing else
on core turns it into a job. Every other class is named by
:func:`parent_class` and, once it passes the same gates (so a claimed or
busy parent is not counted), refused before any lock.

STATUS goes through ``write.put_status``. Events go through
``mcp_dispatch_pg.event.event_put``, the writer ``write.append_event`` wraps,
under the actor ``minter``: ``write.append_event`` fixes the actor to
``plan_dispatch``, which would misattribute the minter's events.

A candidate passes the old statement's gates, read from core:

* a live todo with STATUS ``open`` or ``doing`` (none counts as open) and no
  ``schedule`` key (a watch root's cadence is the schedule pass's);
* no hold: ``halt``, ``halt:*``, ``waiting-for:*``, ``ask-user``,
  ``ask-user:*``, ``child-failed`` (core's name for ``child-failed:<n>``),
  ``child-failed:*``, ``hold:no-dispatch``, or a live ``claimed-by:`` lease;
* no blocking child run: every run state blocks except ``failed`` (it
  bubbles ``child-failed`` onto the parent) and ``cancelled`` (the run never
  did its work, gr508689). ``timed-out`` blocks, as the old list had it;
* no child todo outside the terminal statuses. Stricter than the old
  statement, which let a child parked on ``ask-user`` / ``waiting-for:`` stop
  blocking after a cooldown since the parent's last ``plan_tick``: that bypass
  serves planner parents, which are refused here;
* no retired ancestor (the old pass's ``_drop_orphaned``).

The lock is ``Content.lock`` without waiting: a parent another transaction
holds is skipped, and every gate is read again under the lock.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.event import event_put
from psycopg import Connection

from precis import jobapi
from precis.todocore import read, write
from precis.todocore import status as todocore_status
from precis.todocore import tags as todocore_tags

#: The core actor of the minter's todo events: the old event source.
EVENT_ACTOR = "minter"
#: The one class served on core.
ZERO_LLM = "zero-llm"
#: Refused classes: a planner coroutine, a gripe fix, a runner tag alone.
PLANNER = "planner"
FIX_GRIPE = "fix_gripe"
EXECUTOR_TAG = "executor-tag"
#: Refused class prefix for any other executor lane.
LANE = "lane:"

OPEN_STATUSES = frozenset({"open", "doing"})
_HOLD_NAMES = frozenset({"halt", "ask-user", "child-failed", "hold:no-dispatch"})
_HOLD_PREFIXES = ("halt:", "waiting-for:", "ask-user:", "child-failed:")
#: Child run states that leave the parent dispatchable.
NON_BLOCKING_RUN_STATES = frozenset({"failed", "cancelled"})
BLOCKING_RUN_STATES = tuple(
    s for s in (*jobapi.LIVE, *jobapi.TERMINAL) if s not in NON_BLOCKING_RUN_STATES
)
_PAGE = 1000
_BATCH = 1000
_MAX_DEPTH = 64
#: A tree walk stops adding levels past this many records.
_MAX_TREE = 20_000


def parent_class(row: Record, zero_llm: Collection[str]) -> str | None:
    """The minter class of a todo, or None when it asks for no job."""
    return class_of(read.meta(row), row.tags, zero_llm)


def class_of(
    meta: dict[str, Any], tag_names: Iterable[str], zero_llm: Collection[str]
) -> str | None:
    """:func:`parent_class` from old-style metadata and tag names."""
    tagged = any(t.startswith("executor:") for t in tag_names)
    if "executor" not in meta and "llm_tier" not in meta and not tagged:
        return None
    if "llm_tier" in meta or meta.get("job_type") == "plan_tick":
        return PLANNER
    if meta.get("job_type") == "fix_gripe":
        return FIX_GRIPE
    if "executor" in meta:
        executor = meta["executor"]
        if isinstance(executor, str) and executor in zero_llm:
            return ZERO_LLM
        return f"{LANE}{executor}"
    return EXECUTOR_TAG


def held(row: Record) -> bool:
    """Whether the todo carries a tag that keeps it out of dispatch."""
    return held_by(row.tags)


def held_by(tag_names: Iterable[str]) -> bool:
    """:func:`held` from tag names (an old OPEN value or a core name)."""
    return any(t in _HOLD_NAMES or t.startswith(_HOLD_PREFIXES) for t in tag_names)


def _shape_ok(row: Record, terminal: Collection[str]) -> bool:
    return (
        row.type == "todo"
        and row.retired_at is None
        and todocore_status.status_or_open(row) in OPEN_STATUSES
        and todocore_status.status_or_open(row) not in terminal
        and "schedule" not in read.meta(row)
        and not held(row)
    )


@dataclass
class Found:
    """One candidate scan: served ids in id order, refused ids by class."""

    ported: list[int] = field(default_factory=list)
    refused: dict[str, list[int]] = field(default_factory=dict)


def _batches(ids: list[int]) -> Iterable[list[int]]:
    for start in range(0, len(ids), _BATCH):
        yield ids[start : start + _BATCH]


def busy(connection: Connection[Any], ids: list[int]) -> set[int]:
    """The ids among ``ids`` with a child run that blocks a new mint."""
    out: set[int] = set()
    for batch in _batches(ids):
        where = jobapi.Where(parent=batch, states=BLOCKING_RUN_STATES)
        out.update(
            int(run.parent)
            for run in jobapi.runs(connection, where, limit=None)
            if run.parent is not None
        )
    return out


def retired_ancestry(content: Content, rows: dict[int, Record]) -> set[int]:
    """The ids among ``rows`` with a retired ancestor (retirement is not transitive)."""
    walking = {id: row.parent for id, row in rows.items() if row.parent is not None}
    orphaned: set[int] = set()
    for _ in range(_MAX_DEPTH):
        if not walking:
            break
        parents = read.records(content, set(walking.values()))
        step: dict[int, int] = {}
        for id, parent in walking.items():
            found = parents.get(parent)
            if found is None:
                continue
            if found.retired_at is not None:
                orphaned.add(id)
            elif found.parent is not None:
                step[id] = found.parent
        walking = step
    return orphaned


def candidates(
    content: Content,
    connection: Connection[Any],
    *,
    zero_llm: Collection[str],
    terminal: Collection[str],
    limit: int,
) -> Found:
    """Served candidates up to ``limit`` and every refused one, by id."""
    without = [f"STATUS:{s}" for s in sorted(terminal)]
    rows: dict[int, Record] = {}
    offset = 0
    while True:
        page = content.find(types="todo", without=without, limit=_PAGE, offset=offset)
        assert isinstance(page, list)
        rows.update((row.id, row) for row in page)
        if len(page) < _PAGE:
            break
        offset += len(page)
    with_live_child = {
        row.parent
        for row in rows.values()
        if row.parent is not None
        and row.retired_at is None
        and todocore_status.status_or_open(row) not in terminal
    }
    classed: dict[int, tuple[str, Record]] = {}
    for id in sorted(rows):
        row = rows[id]
        cls = parent_class(row, zero_llm)
        if cls is None or not _shape_ok(row, terminal) or id in with_live_child:
            continue
        classed[id] = (cls, row)
    found = Found()
    if not classed:
        return found
    # Every class passes the same gates before it is served or counted as
    # refused: a claimed or busy planner is not work awaiting a port.
    eligible = {id: row for id, (_, row) in classed.items()}
    blocked = todocore_tags.claimed(content, eligible)
    blocked |= busy(connection, list(eligible))
    blocked |= retired_ancestry(content, eligible)
    for id, (cls, _) in classed.items():
        if id in blocked:
            continue
        if cls == ZERO_LLM:
            found.ported.append(id)
        else:
            found.refused.setdefault(cls, []).append(id)
    found.ported = found.ported[:limit]
    return found


def lock(
    content: Content,
    connection: Connection[Any],
    id: int,
    *,
    zero_llm: Collection[str],
    terminal: Collection[str],
) -> Record | None:
    """Lock a served candidate for the caller's transaction and read it again.

    None when another transaction holds it or a gate no longer passes.
    """
    if not content.lock([id]):
        return None
    row = read.one(content, id)
    if (
        row is None
        or parent_class(row, zero_llm) != ZERO_LLM
        or not _shape_ok(row, terminal)
        or todocore_tags.claimed(content, [id])
        or busy(connection, [id])
        or retired_ancestry(content, {id: row})
    ):
        return None
    children = content.find(
        types="todo", parent=id, without=[f"STATUS:{s}" for s in terminal], limit=1
    )
    return None if children else row


def pending_of_type(connection: Connection[Any], job_type: str) -> bool:
    """Whether a run of ``job_type`` is still pending anywhere."""
    where = jobapi.Where(job_type=job_type, states=jobapi.LIVE)
    return bool(jobapi.runs(connection, where, limit=1))


def event(
    connection: Connection[Any], id: int, name: str, payload: dict[str, Any]
) -> None:
    """Append a todo event under the minter's actor."""
    event_put(connection, record=id, actor=EVENT_ACTOR, event=name, payload=payload)


def hold(content: Content, id: int, tag: str) -> None:
    """Park the todo under a hold tag."""
    content.tag(id, add=[tag])


def settle_pending(
    content: Content, connection: Connection[Any], id: int, job_type: str
) -> None:
    """Close a tick whose job type already has a pending run (``dedupe_pending``)."""
    reason = "previous pending"
    write.stamp(content, id, {"skipped": reason})
    # No done receipt: the old path wrote the STATUS tag alone and recorded
    # the skip as its own event.
    write.put_status(content, id, "done", connection=connection, event=False)
    event(connection, id, "dispatch-skipped", {"reason": reason, "job_type": job_type})


def root_of(content: Content, id: int) -> int:
    """The topmost ancestor of ``id``, retired ones included (itself at the top)."""
    current = id
    for _ in range(_MAX_DEPTH):
        row = read.one(content, current)
        if row is None or row.parent is None:
            break
        current = row.parent
    return current


def tree_ids(content: Content, connection: Connection[Any], root: int) -> list[int]:
    """Every record under ``root`` and ``root``, retired ones included, plus the
    ids of their child runs: the ids the tree's spend is billed to.

    Retired records count, as the old walk had it: spend under a deleted
    parent is still spend. A run's id may equal a record's in another tree;
    the overlap can only raise the sum, never hide spend.
    """
    ids = [root]
    frontier = [root]
    for _ in range(_MAX_DEPTH):
        if not frontier or len(ids) > _MAX_TREE:
            break
        step: list[int] = []
        for parent in frontier:
            offset = 0
            while True:
                page = content.find(
                    parent=parent, retired=True, limit=_PAGE, offset=offset
                )
                assert isinstance(page, list)
                step.extend(row.id for row in page)
                if len(page) < _PAGE:
                    break
                offset += len(page)
        ids.extend(step)
        frontier = step
    runs = [
        run.id
        for batch in _batches(ids)
        for run in jobapi.runs(connection, jobapi.Where(parent=batch), limit=None)
    ]
    return ids + runs


def arm_auto_check(content: Content, row: Record) -> None:
    """Give the parent the ``child_job_succeeded`` check unless it has one."""
    if "auto_check" not in read.meta(row):
        write.stamp(content, row.id, {"auto_check": {"type": "child_job_succeeded"}})


def bump_ticks(content: Content, row: Record) -> int:
    """Count one more minted tick on the parent; return the new count."""
    ticks = (read.integer(row, "tick_count") or 0) + 1
    write.stamp(content, row.id, {"tick_count": ticks})
    return ticks


__all__ = [
    "BLOCKING_RUN_STATES",
    "EVENT_ACTOR",
    "EXECUTOR_TAG",
    "FIX_GRIPE",
    "LANE",
    "PLANNER",
    "ZERO_LLM",
    "Found",
    "arm_auto_check",
    "bump_ticks",
    "busy",
    "candidates",
    "class_of",
    "event",
    "held",
    "held_by",
    "hold",
    "lock",
    "parent_class",
    "pending_of_type",
    "retired_ancestry",
    "root_of",
    "settle_pending",
    "tree_ids",
]
