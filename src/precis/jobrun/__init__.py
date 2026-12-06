"""An independent schema module for leased queue runs and their artifacts.

Register MODULE with mcp_dispatch_pg.Runner to install core and job in a new
database. This package has no application configuration or executor policy;
existing queue callers continue to use jobrows until they explicitly adopt it.
The first migration registers job, job_summary and job_result record types.

SQL functions own transitions and row locks. Wrappers borrow the connection,
open no transaction, commit nothing and retry nothing. Claim selection and take
belong in one caller-owned transaction; result and finish can likewise be atomic.
The unique live idempotency index arbitrates concurrent puts, rolling back a
losing thing creation before returning the winner. Retry preserves the job's
thing but starts with fresh scratch data and claimant state.
Concurrent put/retry arbitration uses READ COMMITTED snapshots. At stronger
isolation, an invisible conflict raises SQLSTATE 40001 with a retry instruction
instead of looping against the same snapshot; transaction retries belong to
the caller.

Candidates repeat the predicate of the live partial index; the shared
eligibility predicate also serves caller-ranked locking and take.
Duplicate ids in lock are returned once, in first occurrence order. Reclaim
events prefer lease-expired when both expiry and a changed boot apply. Holder
identity is retained on terminal runs, and reservations require explicit release.
Sweep leaves a thing and its runs until all its runs fit the selected batch.
It locks the thing before checking membership so a new retry cannot race purge.

Counts must be nonnegative and flags nonnull. RSS minimum counts are positive;
they apply to retained samples, while n counts all observations. Malformed size
metadata uses the empty size key. data_put requires existing data to be an
object or SQL NULL, and removes only keys explicitly patched to JSON null.
All timestamps use statement time; no wrapper changes the session search path.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib.resources import files
from typing import Any

from mcp_dispatch_pg import Holder, Module
from psycopg import Connection
from psycopg.types.json import Jsonb

MODULE = Module("job", files(__package__).joinpath("migrations"))


@dataclass(frozen=True)
class Run:
    """One queue attempt, including retained identity and detached artifacts."""

    id: int
    record: int | None
    attempt: int
    retry_of: int | None
    parent: int | None
    job_type: str
    executor: str
    target_host: str | None
    params: Any
    requires: Any
    origin: str
    share_key: str | None
    prio: int
    score: float | None
    idem_key: str | None
    state: str
    queued_at: datetime
    due_at: datetime
    wake: Any
    claimed_by: Holder | None
    claimed_at: datetime | None
    lease_until: datetime | None
    code: str | None
    reclaims: int
    reserved: Any
    handle: Any
    handle_open: bool
    deadline: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None
    footprint: Any
    summary: str | None
    data: Any
    created_at: datetime
    created_by: str


_RUN_SELECT = """r.id, r.record, r.attempt, r.retry_of, r.parent, r.job_type,
    r.executor, r.target_host, r.params, r.requires, r.origin, r.share_key,
    r.prio, r.score, r.idem_key, r.state, r.queued_at, r.due_at, r.wake,
    (r.claimed_by).host, (r.claimed_by).process, (r.claimed_by).boot,
    r.claimed_at, r.lease_until, r.code, r.reclaims, r.reserved, r.handle,
    r.handle_open, r.deadline, r.started_at, r.finished_at, r.error,
    r.footprint, r.summary, r.data, r.created_at, r.created_by"""
_HOLDER = "ROW(%s, %s, %s)::core.holder"


def _json(value: Any) -> Jsonb | None:
    return None if value is None else Jsonb(value)


def _holder(h: Holder) -> tuple[str, str, str]:
    return h.host, h.process, h.boot


def _scalar(connection: Connection[Any], query: str, values: tuple[Any, ...]) -> Any:
    row = connection.execute(query, values).fetchone()
    assert row is not None
    return row[0]


def _runs(connection: Connection[Any], call: str, values: tuple[Any, ...]) -> list[Run]:
    rows = connection.execute(
        f"SELECT {_RUN_SELECT} FROM {call} AS r WHERE r.id IS NOT NULL", values
    ).fetchall()
    return [
        Run(
            id=row[0],
            record=row[1],
            attempt=row[2],
            retry_of=row[3],
            parent=row[4],
            job_type=row[5],
            executor=row[6],
            target_host=row[7],
            params=row[8],
            requires=row[9],
            origin=row[10],
            share_key=row[11],
            prio=row[12],
            score=row[13],
            idem_key=row[14],
            state=row[15],
            queued_at=row[16],
            due_at=row[17],
            wake=row[18],
            claimed_by=None if row[19] is None else Holder(row[19], row[20], row[21]),
            claimed_at=row[22],
            lease_until=row[23],
            code=row[24],
            reclaims=row[25],
            reserved=row[26],
            handle=row[27],
            handle_open=row[28],
            deadline=row[29],
            started_at=row[30],
            finished_at=row[31],
            error=row[32],
            footprint=row[33],
            summary=row[34],
            data=row[35],
            created_at=row[36],
            created_by=row[37],
        )
        for row in rows
    ]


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
    row = connection.execute(
        "SELECT * FROM job.put(%s, %s, %s, %s, %s, %s::smallint, %s, %s, %s, "
        "%s, %s, %s, %s, %s, %s, %s::real, %s, %s)",
        (
            job_type,
            executor,
            actor,
            Jsonb({} if params is None else params),
            origin,
            prio,
            idem_key,
            parent,
            due_at,
            thing,
            title,
            text,
            target_host,
            _json(requires),
            share_key,
            score,
            deadline,
            _json(data),
        ),
    ).fetchone()
    assert row is not None
    return int(row[0]), bool(row[1])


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
    return _runs(
        connection,
        "job.candidates(%s, %s, %s, %s, %s, %s)",
        (executor, host, n, only_types, not_types, reclaim),
    )


def lock(
    connection: Connection[Any],
    runs: list[int],
    executor: str,
    host: str,
    n: int,
    reclaim: bool = True,
) -> list[Run]:
    """Lock eligible distinct runs in the caller's first occurrence order."""
    return _runs(
        connection,
        "job.lock(%s, %s, %s, %s, %s)",
        (runs, executor, host, n, reclaim),
    )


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
    rows = _runs(
        connection,
        f"job.take(%s, {_HOLDER}, %s, %s, %s)",
        (run, *_holder(h), lease, _json(reserved), code),
    )
    return rows[0] if rows else None


def renew(connection: Connection[Any], run: int, h: Holder, lease: timedelta) -> bool:
    """Renew only while the run is held by this exact holder incarnation."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.renew(%s, {_HOLDER}, %s)",
            (run, *_holder(h), lease),
        )
    )


def finish(
    connection: Connection[Any],
    run: int,
    h: Holder,
    state: str,
    error: str | None = None,
    summary: str | None = None,
    footprint: Any = None,
) -> bool:
    """Finish a held run, retaining claimant identity and its reservation."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.finish(%s, {_HOLDER}, %s, %s, %s, %s)",
            (run, *_holder(h), state, error, summary, _json(footprint)),
        )
    )


def result(
    connection: Connection[Any],
    run: int,
    h: Holder,
    type: str,
    actor: str,
    title: str | None = None,
    text: str | None = None,
    data: Any = None,
    under: int | None = None,
) -> int | None:
    """Write a result under a live thing while retaining the run's row lock."""
    value = _scalar(
        connection,
        f"SELECT job.result(%s, {_HOLDER}, %s, %s, %s, %s, %s, %s)",
        (run, *_holder(h), type, actor, title, text, _json(data), under),
    )
    return None if value is None else int(value)


def yield_run(
    connection: Connection[Any], run: int, h: Holder, due_at: datetime | None = None
) -> bool:
    """Give a running run back to the queue, optionally delaying its next claim."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.yield(%s, {_HOLDER}, %s)",
            (run, *_holder(h), due_at),
        )
    )


def wait(
    connection: Connection[Any],
    run: int,
    h: Holder,
    state: str,
    wake: Any = None,
    due_at: datetime | None = None,
) -> bool:
    """Park a running run in a waiting state and release its holder and lease."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.wait(%s, {_HOLDER}, %s, %s, %s)",
            (run, *_holder(h), state, _json(wake), due_at),
        )
    )


def wake(connection: Connection[Any], run: int, due_at: datetime | None = None) -> bool:
    """Requeue a waiting run and clear the condition it was waiting for."""
    return bool(_scalar(connection, "SELECT job.wake(%s, %s)", (run, due_at)))


def cancel(connection: Connection[Any], run: int) -> str | None:
    """Cancel unheld work or ask its running holder to stop, returning its state."""
    value = _scalar(connection, "SELECT job.cancel(%s)", (run,))
    return None if value is None else str(value)


def close(
    connection: Connection[Any],
    run: int,
    state: str,
    error: str | None = None,
    expect: list[str] | None = None,
    force: bool = False,
) -> bool:
    """Close nonterminal work subject to the expected state and lease checks."""
    return bool(
        _scalar(
            connection,
            "SELECT job.close(%s, %s, %s, %s, %s)",
            (run, state, error, expect, force),
        )
    )


def retry(
    connection: Connection[Any], run: int, actor: str, due_at: datetime | None = None
) -> int:
    """Create the one retry of a terminal run or return its existing successor."""
    return int(
        _scalar(connection, "SELECT job.retry(%s, %s, %s)", (run, actor, due_at))
    )


def unreserve(connection: Connection[Any], run: int) -> Any:
    """Atomically remove and return the reservation, at most once."""
    return _scalar(connection, "SELECT job.unreserve(%s)", (run,))


def data_put(connection: Connection[Any], run: int, patch: dict[str, Any]) -> bool:
    """Merge an object patch, removing top-level keys patched to JSON null."""
    return bool(_scalar(connection, "SELECT job.data_put(%s, %s)", (run, Jsonb(patch))))


def handle_set(connection: Connection[Any], run: int, h: Holder, handle: Any) -> bool:
    """Store and open the executor handle only while held by this holder."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.handle_set(%s, {_HOLDER}, %s)",
            (run, *_holder(h), _json(handle)),
        )
    )


def handle_close(connection: Connection[Any], run: int) -> bool:
    """Close an open executor handle, retaining its contents."""
    return bool(_scalar(connection, "SELECT job.handle_close(%s)", (run,)))


def attach(
    connection: Connection[Any], run: int, name: str, media: str, bytes: bytes
) -> None:
    """Insert or replace a named attachment in the caller's transaction."""
    connection.execute("SELECT job.attach(%s, %s, %s, %s)", (run, name, media, bytes))


def event(
    connection: Connection[Any],
    run: int,
    event: str,
    actor: str,
    payload: Any = None,
) -> int:
    """Append an event tied to the run and its optional record."""
    return int(
        _scalar(
            connection,
            "SELECT job.event(%s, %s, %s, %s)",
            (run, event, actor, _json(payload)),
        )
    )


def rss_p95(
    connection: Connection[Any], job_type: str, size: str = "", min_samples: int = 1
) -> float | None:
    """Read the 95th percentile when enough retained samples exist."""
    value = _scalar(
        connection, "SELECT job.rss_p95(%s, %s, %s)", (job_type, size, min_samples)
    )
    return None if value is None else float(value)


def sweep(
    connection: Connection[Any], before: datetime, actor: str, n: int = 1000
) -> int:
    """Remove a bounded oldest batch of terminal runs and eligible job things."""
    return int(_scalar(connection, "SELECT job.sweep(%s, %s, %s)", (before, actor, n)))


def pin(
    connection: Connection[Any], run: int, host: str | None, was: str | None = None
) -> bool:
    """Compare and set a nonterminal run's host pin; None clears the pin."""
    return bool(_scalar(connection, "SELECT job.pin(%s, %s, %s)", (run, host, was)))
