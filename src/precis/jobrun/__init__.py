"""Original application API for leased queue runs and their artifacts.

The precis_jobrun module owns the PostgreSQL contract and the SQL resources.
Only this compatibility interface accepts a bare holder on first-take
writes. All later updates require the captured grant. The application
also retains its existing administrative deadline override. Restart scans
belong to the worker and use precis_jobrun.Restart directly.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from psycopg import Connection

import precis_jobrun as native
from precis_jobrun import (
    LIVE,
    MODULE,
    TERMINAL,
    By,
    Claim,
    Count,
    Event,
    Footprint,
    Holder,
    Order,
    ReadColumns,
    ReadProjection,
    Run,
    Time,
    Where,
    adopt_cancel,
    attach,
    cancel,
    count,
    data_cas,
    data_put,
    footprints,
    get,
    handle_close,
    history,
    hold,
    holder_beat,
    holder_current,
    lane_seconds,
    nonnegative,
    pick,
    pin,
    prio,
    retry,
    rss_p95,
    runs,
    sweep,
    try_hold,
    unreserve,
    wake,
)

__all__ = [
    "LIVE",
    "MODULE",
    "TERMINAL",
    "By",
    "Claim",
    "Count",
    "Event",
    "Footprint",
    "Holder",
    "Order",
    "ReadColumns",
    "ReadProjection",
    "Run",
    "Time",
    "Where",
    "adopt_cancel",
    "attach",
    "cancel",
    "candidates",
    "close",
    "count",
    "data_cas",
    "data_put",
    "deadline",
    "event",
    "finish",
    "footprints",
    "get",
    "handle_close",
    "handle_set",
    "history",
    "hold",
    "holder_beat",
    "holder_current",
    "identity",
    "lane_seconds",
    "lock",
    "nonnegative",
    "owns",
    "pick",
    "pin",
    "prio",
    "put",
    "renew",
    "result",
    "retry",
    "rss_p95",
    "runs",
    "sweep",
    "take",
    "try_hold",
    "unreserve",
    "wait",
    "wake",
    "yield_run",
]


def identity(h: Holder | Claim) -> Holder:
    """Return the process identity without granting a later generation."""
    return h.holder if isinstance(h, Claim) else h


def _captured(run: int, h: Holder | Claim) -> Claim | None:
    # Only the existing application calls accept a bare holder. This never
    # consults the current row on behalf of an earlier dispatch.
    claim = h if isinstance(h, Claim) else Claim(run, h, 1)
    if type(run) is int and claim.run == run and native.valid_claim(claim):
        return claim
    return None


def owns(connection: Connection[Any], run: int, h: Holder | Claim) -> bool:
    """Check only the supplied dispatch or the original first take."""
    claim = _captured(run, h)
    return claim is not None and native.owns(connection, run, claim)


def deadline(
    connection: Connection[Any], run: int, at: datetime, h: Holder | Claim | None = None
) -> bool:
    """Set a live run's deadline, optionally requiring its exact holder."""
    if h is None:
        return native.set_deadline(connection, run, at)
    claim = _captured(run, h)
    return claim is not None and native.deadline(connection, run, at, claim)


def renew(
    connection: Connection[Any], run: int, h: Holder | Claim, lease: timedelta
) -> bool:
    """Renew only while the run is held by this exact holder incarnation."""
    claim = _captured(run, h)
    return claim is not None and native.renew(connection, run, claim, lease)


def yield_run(
    connection: Connection[Any],
    run: int,
    h: Holder | Claim,
    due_at: datetime | None = None,
) -> bool:
    """Give a running run back to the queue, optionally delaying its next claim."""
    claim = _captured(run, h)
    return claim is not None and native.yield_run(connection, run, claim, due_at)


def handle_set(
    connection: Connection[Any], run: int, h: Holder | Claim, handle: Any
) -> bool:
    """Store and open the executor handle only while held by this holder."""
    claim = _captured(run, h)
    return claim is not None and native.handle_set(connection, run, claim, handle)


def put(
    connection: Connection[Any],
    job_type: str,
    executor: str,
    actor: str,
    params: Any = None,
    origin: str = "background",
    prio: int = 5,
    idem_key: str | None = None,
    parent: int | None = None,
    due_at: datetime | None = None,
    thing: bool = False,
    title: str | None = None,
    text: str | None = None,
    target_host: str | None = None,
    requires: Any = None,
    share_key: str | None = None,
    score: float | None = None,
    deadline: datetime | None = None,
    data: Any = None,
) -> tuple[int, bool]:
    """Enqueue a run, returning its number and whether it was created.

    Omitted or None params serialize as an empty object. Other None JSON
    arguments select SQL NULL. A null due time selects statement time.
    """
    request = native.Submission(
        job_type=job_type,
        executor=executor,
        actor=actor,
        params=params,
        origin=origin,
        prio=prio,
        idem_key=idem_key,
        parent=parent,
        due_at=due_at,
        thing=thing,
        title=title,
        text=text,
        target_host=target_host,
        requires=requires,
        share_key=share_key,
        score=score,
        deadline=deadline,
        data=data,
    )
    return native.put(connection, request)


def candidates(
    connection: Connection[Any],
    executor: str,
    host: str,
    n: int,
    only_types: list[str] | None = None,
    not_types: list[str] | None = None,
    reclaim: bool = True,
) -> list[Run]:
    """Lock up to n eligible runs in default queue order, skipping locked rows."""
    request = native.Search(
        executor=executor,
        host=host,
        only_types=only_types,
        not_types=not_types,
        reclaim=reclaim,
    )
    return native.candidates(connection, n, request)


def lock(
    connection: Connection[Any],
    runs: list[int],
    executor: str,
    host: str,
    n: int,
    reclaim: bool = True,
) -> list[Run]:
    """Lock eligible distinct runs in the caller's first occurrence order."""
    request = native.Selection(executor=executor, host=host, reclaim=reclaim)
    return native.lock(connection, runs, n, request)


def take(
    connection: Connection[Any],
    run: int,
    h: Holder,
    lease: timedelta,
    reserved: Any = None,
    code: str | None = None,
) -> Run | None:
    """Stamp an eligible run and register this holder in the same transaction.

    ``reserved`` replaces what the row held. On a reclaim the dead claim's
    reservation is in the ``Run`` that ``candidates`` or ``lock`` returned;
    settle it before taking the run.
    """
    request = native.InitialLease(holder=h, lease=lease, reserved=reserved, code=code)
    return native.take(connection, run, request)


def finish(
    connection: Connection[Any],
    run: int,
    h: Holder | Claim,
    state: str,
    error: str | None = None,
    summary: str | None = None,
    footprint: Any = None,
) -> bool:
    """Finish a held run, retaining claimant identity and its reservation."""
    request = native.Completion(
        state=state, error=error, summary=summary, footprint=footprint
    )
    claim = _captured(run, h)
    if claim is None:
        return False
    return native.finish(connection, run, claim, request)


def result(
    connection: Connection[Any],
    run: int,
    h: Holder | Claim,
    type: str,
    actor: str,
    title: str | None = None,
    text: str | None = None,
    data: Any = None,
    under: int | None = None,
) -> int | None:
    """Write a result under a live thing while retaining the run's row lock."""
    request = native.Output(
        type=type, actor=actor, title=title, text=text, data=data, under=under
    )
    claim = _captured(run, h)
    if claim is None:
        return None
    return native.result(connection, run, claim, request)


def wait(
    connection: Connection[Any],
    run: int,
    h: Holder | Claim,
    state: str,
    wake: Any = None,
    due_at: datetime | None = None,
) -> bool:
    """Park a running run in a waiting state and release its holder and lease."""
    request = native.Wait(state=state, wake=wake, due_at=due_at)
    claim = _captured(run, h)
    if claim is None:
        return False
    return native.wait(connection, run, claim, request)


def close(
    connection: Connection[Any],
    run: int,
    state: str,
    error: str | None = None,
    expect: list[str] | None = None,
    force: bool = False,
) -> bool:
    """Close nonterminal work subject to the expected state and lease checks."""
    request = native.Closure(state=state, error=error, expect=expect, force=force)
    return native.close(connection, run, request)


def event(
    connection: Connection[Any],
    run: int,
    event: str,
    actor: str,
    payload: Any = None,
    *,
    record: int | None = None,
) -> int:
    """Append an event on the run's thing or, explicitly, its parent."""
    entry = native.EventWrite(event, actor, payload, record)
    return native.event(connection, run, entry)
