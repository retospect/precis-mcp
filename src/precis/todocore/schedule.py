"""Recurring todos on core: candidates, the claim, tick stamps and the tick mint.

Serves the first half of the schedule pass (``precis.workers.schedule.worker``)
on a copied database. Replaces ``todorows.queues.eligible_recurring_todo_ids``
(``eligible_ids``), ``todorows.locks.eligible_recurring_todo`` (``claim``),
``todorows.data.live_child_with_tick_stamp`` (``stamped``) and
``jobrows.history.planning.open_previous_tick`` (``open_previous_tick``).

The schedule lives where the copy put it: ``schedule``, ``deliver``,
``executor``, ``job_type`` and ``params`` are ``Record.data`` keys of the
recurring todo, and the tick stamp ``spawned_for_tick`` is a data key of each
child it spawned. None of them is a state key (``read.STATE_KEYS``). The todo
kind declares no data keys, so ``Content.find(where=...)`` cannot select
them; ``scheduled_ids`` finds the few scheduled todos with one id-only query
on ``core.record`` and every value is then read through ``Content``.

The claim is ``Content.lock`` without waiting on the recurring record inside
the caller's transaction: the core form of the old ``FOR UPDATE SKIP LOCKED``
row lock. A record another transaction holds is skipped, as before.

When a schedule last fired is one value, owned here: the state key
``schedule.last_fired`` on the recurring record (``LAST_FIRED_KEY``), the
wall time of its last mint, as the old newest ``schedule:spawn`` event gave
it. ``mint_tick`` sets it in the transaction that writes the child and its
spawn event, under the claim, so a tick at or before it never comes due
again, whatever happens to the child afterwards (retired, closed, moved).
It is not the tick a stamp names: a backfill tick minted late, or ticks a
collision skipped, must not come due again (the old pass never revisited
them).

The copy carried no spawn events, so content migration ``0005`` seeds the
watermark from the frozen ``ref_events`` of every copied recurring; a tick
the old pass minted and retired before the copy is in it. A recurring
without the key falls back to the creation time of its newest stamped
child, retired ones included (history copied after that migration ran);
the next mint writes the key.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.event import event_put
from psycopg import Connection

from precis import jobapi
from precis.todocore import read, status, tags, write

#: The child's tick stamp: ``YYYY-MM-DDTHH:MM+00:00``, or ``<tick>~retry<n>``
#: for a deliverable retry. A data key, as the copy left it.
STAMP_KEY = "spawned_for_tick"

#: The old event source of the schedule pass; content migration 0005
#: registers it as a core actor.
EVENT_ACTOR = "schedule"

#: The recurring's watermark: when it last fired (see the module docstring).
LAST_FIRED_KEY = "schedule.last_fired"

#: Priority of a spawned tick: the old ``prio`` column, a tag on core.
TICK_PRIO_TAG = "PRIO:2"

#: Statuses that end a spawned tick for the previous-tick guard, as the old
#: reader listed them.
_TICK_DONE = frozenset({"done", "won't-do", "auto-timeout", "failed"})

#: Statuses that end a todo under a tick, as the old reader listed them.
_TODO_DONE = ("done", "won't-do")

#: Page size of the last-tick walk: the newest child is usually stamped.
_LAST_TICK_PAGE = 50

#: How long before its tick a stamped child may have been created (clock skew
#: between hosts); a stamp is only looked for among children this recent.
_STAMP_SKEW = timedelta(days=1)


@dataclass(frozen=True)
class Recurring:
    """The fields the pass reads from one locked recurring todo."""

    id: int
    title: str | None
    schedule: dict[str, Any]
    executor: str | None
    job_type: str | None
    params: Any
    deliver: dict[str, Any] | None
    last_fired: datetime | None


def _children(
    content: Content,
    parent: int,
    *,
    since: datetime | None = None,
    retired: bool = False,
    without: Collection[str] = (),
    limit: int | None = None,
    page: int = 1000,
) -> Iterator[Record]:
    """Todo children of ``parent``, newest first, paged."""
    offset = 0
    page = page if limit is None else min(limit, page)
    while True:
        rows = content.find(
            types="todo",
            parent=parent,
            since=since,
            retired=retired,
            without=list(without),
            order="created",
            limit=page,
            offset=offset,
        )
        assert isinstance(rows, list)
        yield from rows
        offset += len(rows)
        if len(rows) < page or (limit is not None and offset >= limit):
            return


def scheduled_ids(connection: Connection[Any]) -> list[int]:
    """Ids of live todos whose data has a ``schedule`` key, ascending.

    The one direct read of ``core.record``: an id probe for a key the todo
    kind does not declare. Callers read the records through ``Content``.
    """
    rows = connection.execute(
        "SELECT id FROM core.record WHERE type = 'todo' AND retired_at IS NULL "
        "AND data ? 'schedule' ORDER BY id"
    ).fetchall()
    return [int(row[0]) for row in rows]


def eligible(
    row: Record,
    *,
    excluded_builtin: str,
    one_shot_ineligible: Collection[str],
    cron_ineligible: Collection[str],
) -> bool:
    """The old candidate predicate on one record.

    A live todo with a ``schedule`` key, not the excluded builtin, whose
    STATUS (``open`` without one) is outside the ineligible set of its shape:
    ``one_shot_ineligible`` when the schedule has an ``at`` key, else
    ``cron_ineligible``.
    """
    meta = read.meta(row)
    if row.type != "todo" or row.retired_at is not None or "schedule" not in meta:
        return False
    if (read.text(row, "builtin") or "") == excluded_builtin:
        return False
    schedule = meta["schedule"]
    one_shot = isinstance(schedule, dict) and "at" in schedule
    ineligible = one_shot_ineligible if one_shot else cron_ineligible
    return status.status_or_open(row) not in ineligible


def eligible_ids(
    content: Content,
    connection: Connection[Any],
    *,
    excluded_builtin: str,
    one_shot_ineligible: Collection[str],
    cron_ineligible: Collection[str],
) -> list[Record]:
    """Eligible recurring todos, ascending by id; no locks."""
    rows = read.records(content, scheduled_ids(connection))
    return [
        row
        for _, row in sorted(rows.items())
        if eligible(
            row,
            excluded_builtin=excluded_builtin,
            one_shot_ineligible=one_shot_ineligible,
            cron_ineligible=cron_ineligible,
        )
    ]


def one_shot(row: Record) -> bool:
    """Whether the recurring's schedule is a one-shot (an ``at`` key)."""
    schedule = read.value(row, "schedule")
    return isinstance(schedule, dict) and "at" in schedule


@dataclass(frozen=True)
class Candidates:
    """One pass's work: cron recurrings up to the limit, and the one-shots.

    One-shots are not on core yet; they are listed apart so a deferred one
    never takes a cron recurring's place under the limit.
    """

    cron: list[int]
    one_shot: list[int]


def candidates(
    content: Content,
    connection: Connection[Any],
    *,
    excluded_builtin: str,
    one_shot_ineligible: Collection[str],
    cron_ineligible: Collection[str],
    limit: int,
) -> Candidates:
    """Eligible recurring ids, ascending: at most ``limit`` cron ones; no locks."""
    rows = eligible_ids(
        content,
        connection,
        excluded_builtin=excluded_builtin,
        one_shot_ineligible=one_shot_ineligible,
        cron_ineligible=cron_ineligible,
    )
    return Candidates(
        cron=[row.id for row in rows if not one_shot(row)][:limit],
        one_shot=[row.id for row in rows if one_shot(row)],
    )


def _last_stamped_mint(content: Content, parent: int) -> datetime | None:
    """When the newest stamped child was minted, retired included; None before one.

    Walks the children newest first until a stamped one, through all of them
    if needed: ordinary children after the last mint do not hide it.
    """
    for row in _children(content, parent, retired=True, page=_LAST_TICK_PAGE):
        if read.value(row, STAMP_KEY) is not None:
            return row.created_at
    return None


def last_fired(content: Content, parent: int) -> datetime | None:
    """When the recurring last fired: its watermark, else its newest stamped mint."""
    found = content.states(LAST_FIRED_KEY, id=parent).get(LAST_FIRED_KEY)
    if isinstance(found, str):
        at = datetime.fromisoformat(found)
        return at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return _last_stamped_mint(content, parent)


def recurring(content: Content, row: Record) -> Recurring:
    """The pass's fields of one recurring todo record."""
    schedule = read.value(row, "schedule")
    deliver = read.value(row, "deliver")
    return Recurring(
        id=row.id,
        title=row.title,
        schedule=dict(schedule) if isinstance(schedule, dict) else {},
        executor=read.text(row, "executor"),
        job_type=read.text(row, "job_type"),
        params=read.value(row, "params"),
        deliver=dict(deliver) if isinstance(deliver, dict) and deliver else None,
        last_fired=last_fired(content, row.id),
    )


def claim(
    content: Content,
    id: int,
    *,
    excluded_builtin: str,
    one_shot_ineligible: Collection[str],
    cron_ineligible: Collection[str],
) -> Recurring | None:
    """Lock and recheck one recurring todo in the caller's transaction.

    None when another transaction holds it, or when it was retired, removed,
    paused or resolved since the candidate read.
    """
    try:
        if not content.lock([id]):
            return None
    except PermissionError:
        return None
    row = read.one(content, id)
    if row is None or not eligible(
        row,
        excluded_builtin=excluded_builtin,
        one_shot_ineligible=one_shot_ineligible,
        cron_ineligible=cron_ineligible,
    ):
        return None
    return recurring(content, row)


def stamped(content: Content, parent: int, stamp: str, *, tick: datetime) -> bool:
    """Whether a live child of ``parent`` carries the tick stamp."""
    return any(
        read.text(row, STAMP_KEY) == stamp
        for row in _children(content, parent, since=tick - _STAMP_SKEW)
    )


def open_previous_tick(
    content: Content,
    connection: Connection[Any],
    parent: int,
    *,
    since: datetime,
    settled_job_statuses: Collection[str],
) -> bool:
    """Whether a tick spawned since ``since`` is still in flight.

    A live stamped child is in flight unless its STATUS ends it or it carries
    ``child-failed``, and only while its work is owed: no run yet, a run whose
    state is not in ``settled_job_statuses``, or a live todo under it.
    """
    ticks = [
        row
        for row in _children(content, parent, since=since)
        if read.value(row, STAMP_KEY) is not None
        and status.status_or_open(row) not in _TICK_DONE
        and not any(
            name == "child-failed" or name.startswith("child-failed:")
            for name in tags.open_names(row)
        )
    ]
    if not ticks:
        return False
    runs = jobapi.runs(connection, jobapi.Where(parent=[row.id for row in ticks]))
    by_tick: dict[int, list[jobapi.Run]] = {}
    for run in runs:
        if run.parent is not None:
            by_tick.setdefault(run.parent, []).append(run)
    settled = set(settled_job_statuses)
    for row in ticks:
        found = by_tick.get(row.id, [])
        if not found or any(run.state not in settled for run in found):
            return True
        if next(
            _children(content, row.id, without=[f"STATUS:{s}" for s in _TODO_DONE]),
            None,
        ):
            return True
    return False


def mint_tick(
    content: Content,
    connection: Connection[Any],
    rec: Recurring,
    *,
    title: str,
    stamp: str,
    fired_at: datetime,
    extra: dict[str, Any] | None = None,
) -> int:
    """Mint one open tick child, log its spawn event and move the watermark.

    The child goes through the factory's todo mint (``write.mint_ask``) on the
    caller's transaction, so the data/state split matches every other core
    todo mint; the spawn event and ``LAST_FIRED_KEY`` (``fired_at``) commit
    or roll back with it. Returns the child's id.
    """
    meta: dict[str, Any] = {STAMP_KEY: stamp}
    if rec.executor:
        meta["executor"] = rec.executor
    if rec.job_type:
        meta["job_type"] = rec.job_type
    if rec.params is not None:
        meta["params"] = rec.params
    if extra:
        meta.update(extra)
    child = write.mint_ask(
        content,
        title=title,
        text=None,
        parent_id=rec.id,
        meta=meta,
        tags=("STATUS:open", TICK_PRIO_TAG),
    )
    event_put(
        connection,
        record=rec.id,
        actor=EVENT_ACTOR,
        event="spawn",
        payload={"tick": stamp, "child_id": child},
    )
    content.state(rec.id, LAST_FIRED_KEY, fired_at.isoformat())
    return child
