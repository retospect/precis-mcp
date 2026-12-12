"""An independent schema module for leased queue runs and their artifacts.

Register MODULE with mcp_dispatch_pg.Runner to install core and job in a new
database. This package has no application configuration or executor policy;
existing queue callers continue to use jobrows until they explicitly adopt it.
The first migration registers job, job_summary and job_result record types.

SQL functions own writes and transition locks. Wrappers borrow the connection,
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
Workers advertise their holder before claiming so a restart invalidates old
leases even when no fresh queued run is available to take.
Deadline writes with a holder require that exact claim; without a holder they
accept any live run so a caller can extend work across claim transitions.
Sweep leaves a thing and its runs until all its runs fit the selected batch.
It locks the thing before checking membership so a new retry cannot race purge.
Events may target a run's thing or its parent. Parent audit history survives
run retention, allowing recovery decisions after the queue attempt is swept.

Counts must be nonnegative and flags nonnull. RSS minimum counts are positive;
they apply to retained samples, while n counts all observations. Malformed size
metadata uses the empty size key. data_put requires existing data to be an
object or SQL NULL, and removes only keys explicitly patched to JSON null.
All timestamps use statement time; no wrapper changes the session search path.

Reads compose only fixed predicates and enumerated columns, binding every
value. An unfiltered listing needs a limit; unfiltered counts are intentional.
Row locks belong to the caller's transaction, including locks acquired by hold
and pick. History filters event names before taking the newest events per run.
Finished ordering puts missing finish times last; grouped counts sort keys with
nulls first. Read limits are nonnegative, with zero returning no rows.

Lane seconds aggregate every matching run without a listing limit. The last
served host and stop time survive holder release on yield and wait. A new take
retains the first start time, so resumed service includes the intervening gap
and attributes the whole span to the latest host.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib.resources import files
from typing import Any, Literal, get_args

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
    served_host: str | None = None
    served_until: datetime | None = None
    apply: str | None = None
    apply_why: str | None = None
    applied_at: datetime | None = None


_RUN_SELECT = """r.id, r.record, r.attempt, r.retry_of, r.parent, r.job_type,
    r.executor, r.target_host, r.params, r.requires, r.origin, r.share_key,
    r.prio, r.score, r.idem_key, r.state, r.queued_at, r.due_at, r.wake,
    (r.claimed_by).host, (r.claimed_by).process, (r.claimed_by).boot,
    r.claimed_at, r.lease_until, r.code, r.reclaims, r.reserved, r.handle,
    r.handle_open, r.deadline, r.started_at, r.finished_at, r.error,
    r.footprint, r.summary, r.data, r.created_at, r.created_by,
    r.served_host, r.served_until"""
# The legacy projection in jobrows.names shares _RUN_SELECT and has no
# result-apply state; its runs keep the None defaults.
_RUN_COLUMNS = _RUN_SELECT + ", r.apply, r.apply_why, r.applied_at"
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
        f"SELECT {_RUN_COLUMNS} FROM {call} AS r WHERE r.id IS NOT NULL", values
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
            served_host=row[38],
            served_until=row[39],
            apply=row[40],
            apply_why=row[41],
            applied_at=row[42],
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


def holder_beat(connection: Connection[Any], h: Holder) -> None:
    """Advertise this worker incarnation before selecting dead claims."""
    connection.execute(f"SELECT core.holder_beat({_HOLDER})", _holder(h))


def renew(connection: Connection[Any], run: int, h: Holder, lease: timedelta) -> bool:
    """Renew only while the run is held by this exact holder incarnation."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.renew(%s, {_HOLDER}, %s)",
            (run, *_holder(h), lease),
        )
    )


def deadline(
    connection: Connection[Any], run: int, at: datetime, h: Holder | None = None
) -> bool:
    """Set a live run's deadline, optionally requiring its exact holder."""
    if h is None:
        return bool(_scalar(connection, "SELECT job.deadline(%s, %s)", (run, at)))
    return bool(
        _scalar(
            connection,
            f"SELECT job.deadline(%s, %s, {_HOLDER})",
            (run, at, *_holder(h)),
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


def data_cas(
    connection: Connection[Any], run: int, key: str, expected: Any, new: Any
) -> bool:
    """Compare-and-set ONE top-level key of the run's data, in one statement:
    ``key`` becomes ``new`` only while its current value IS NOT DISTINCT
    FROM ``expected`` (``None`` = the key is absent; JSON null is never a
    value here). ``True`` when it was applied. Every other key is left as
    it is. A concurrent writer of the same row blocks on its lock and then
    re-checks the condition against the committed row, so of two writers
    that both expected the same prior value exactly one applies; the other
    gets ``False`` and re-reads. Data that is not an object (or NULL) and a
    missing run apply nothing."""
    if not key or new is None:
        raise ValueError("Pass a key and a non-null new value")
    row = connection.execute(
        "UPDATE job.run AS r SET data = pg_catalog.jsonb_set("
        "COALESCE(r.data, '{}'::jsonb), ARRAY[%s::text], %s::jsonb, true) "
        "WHERE r.id = %s "
        "AND (r.data IS NULL OR pg_catalog.jsonb_typeof(r.data) = 'object') "
        "AND (r.data -> %s::text) IS NOT DISTINCT FROM %s::jsonb "
        "RETURNING 1",
        (key, Jsonb(new), run, key, _json(expected)),
    ).fetchone()
    return row is not None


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
    *,
    record: int | None = None,
) -> int:
    """Append an event on the run's thing or, explicitly, its parent."""
    return int(
        _scalar(
            connection,
            "SELECT job.event(%s, %s, %s, %s, %s)",
            (run, event, actor, _json(payload), record),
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


def prio(connection: Connection[Any], runs: Sequence[int], prio: int) -> int:
    """Set live runs' priority, counting each matching run once."""
    return int(
        _scalar(
            connection,
            "SELECT job.prio(%s::bigint[], %s::smallint)",
            (None if runs is None else list(runs), prio),
        )
    )


LIVE: tuple[str, ...] = (
    "queued",
    "yielded",
    "running",
    "cancel_requested",
    "waiting_children",
    "waiting_time",
    "waiting_ask_user",
    "waiting_manual_kick",
    "parked",
)
TERMINAL: tuple[str, ...] = ("succeeded", "failed", "cancelled", "timed-out")
Order = Literal["newest", "oldest", "queue", "finished"]
By = Literal[
    "executor",
    "job_type",
    "state",
    "origin",
    "target_host",
    "share_key",
    "parent",
    "record",
    "holder_host",
    "holder_process",
    "code",
]
Time = Literal[
    "created_at", "queued_at", "due_at", "claimed_at", "started_at", "finished_at"
]


@dataclass(frozen=True)
class Where:
    """AND-combined run predicates; None omits a field, empty sequences match none."""

    ids: Sequence[int] | None = None
    record: int | Sequence[int] | None = None
    parent: int | Sequence[int] | None = None
    job_type: str | Sequence[str] | None = None
    executor: str | None = None
    target_host: str | None = None
    for_host: str | None = None  # Unpinned runs or runs pinned to this host.
    states: Sequence[str] | None = None
    idem_key: str | None = None
    idem_prefix: str | None = None
    origin: str | None = None
    share_key: str | None = None
    holder_host: str | Sequence[str] | None = None
    holder_process: str | None = None
    lease: Literal["live", "dead"] | None = None
    handle_open: bool | None = None
    reserved_host: str | None = None
    wake_kind: str | None = None
    params: Mapping[str, Any] | None = None
    data: Mapping[str, Any] | None = None
    time: Time = "created_at"
    since: datetime | None = None
    until: datetime | None = None
    after: int | None = None
    #: Runs numbered below this one only (the upper twin of ``after``).
    before: int | None = None


@dataclass(frozen=True)
class Count:
    """One group, including the ungrouped empty result with key () and n zero."""

    key: tuple[Any, ...]
    n: int
    oldest_queued: datetime | None
    newest_claimed: datetime | None
    newest_finished: datetime | None


@dataclass(frozen=True)
class Event:
    """One core event attributed to a run and optionally its thing."""

    id: int
    run: int
    record: int | None
    event: str
    actor: str
    at: datetime
    payload: Any


@dataclass(frozen=True)
class Footprint:
    """Observation count and percentiles of the retained RSS samples."""

    job_type: str
    size: str
    n: int
    kept: int
    p50: float | None
    p95: float | None


_ORDERS = {
    "newest": "r.id DESC",
    "oldest": "r.id ASC",
    "queue": "r.prio, r.queued_at, r.id",
    "finished": "r.finished_at DESC NULLS LAST, r.id DESC",
}
_GROUPS = {
    "executor": "r.executor",
    "job_type": "r.job_type",
    "state": "r.state",
    "origin": "r.origin",
    "target_host": "r.target_host",
    "share_key": "r.share_key",
    "parent": "r.parent",
    "record": "r.record",
    "holder_host": "(r.claimed_by).host",
    "holder_process": "(r.claimed_by).process",
    "code": "r.code",
}
_TIMES = {name: "r." + name for name in get_args(Time)}


def _choice(name: str, value: str, allowed: Sequence[str]) -> None:
    if value not in allowed:
        raise ValueError(f"{name} must be one of: {', '.join(allowed)}; got {value!r}")


def _nonnegative(name: str, value: int | None) -> None:
    if value is not None and (not isinstance(value, int) or value < 0):
        raise ValueError(f"Pass a nonnegative integer for {name}")


def _where(where: Where) -> tuple[str, tuple[Any, ...], bool]:
    _choice("time", where.time, tuple(_TIMES))
    if where.states is not None:
        for state in where.states:
            _choice("state", state, LIVE + TERMINAL)
    if where.lease is not None:
        _choice("lease", where.lease, ("live", "dead"))
    clauses: list[str] = []
    values: list[Any] = []
    for column, value, cast in (
        ("r.id", where.ids, "bigint"),
        ("r.record", where.record, "bigint"),
        ("r.parent", where.parent, "bigint"),
        ("r.job_type", where.job_type, "text"),
        ("r.state", where.states, "text"),
        ("(r.claimed_by).host", where.holder_host, "text"),
    ):
        if value is not None:
            items = [value] if isinstance(value, (int, str)) else list(value)
            clauses.append(f"{column} = ANY(%s::{cast}[])")
            values.append(items)
    for column, value in (
        ("r.executor", where.executor),
        ("r.target_host", where.target_host),
        ("r.idem_key", where.idem_key),
        ("r.origin", where.origin),
        ("r.share_key", where.share_key),
        ("(r.claimed_by).process", where.holder_process),
        ("r.handle_open", where.handle_open),
        ("r.reserved ->> 'host'", where.reserved_host),
        ("r.wake ->> 'kind'", where.wake_kind),
    ):
        if value is not None:
            clauses.append(f"{column} = %s")
            values.append(value)
    if where.for_host is not None:
        clauses.append("(r.target_host IS NULL OR r.target_host = %s)")
        values.append(where.for_host)
    if where.idem_prefix is not None:
        # A fixed escape character avoids dependence on string literal settings.
        prefix = where.idem_prefix.replace("!", "!!").replace("%", "!%")
        prefix = prefix.replace("_", "!_")
        clauses.append("r.idem_key LIKE %s ESCAPE '!'")
        values.append(prefix + "%")
    if where.lease is not None:
        clauses.extend(
            (
                "r.state IN ('running', 'cancel_requested')",
                "r.claimed_by IS NOT NULL",
            )
        )
        dead = "core.lease_dead(r.claimed_by, r.lease_until)"
        clauses.append(dead if where.lease == "dead" else f"NOT {dead}")
    for column, document in (("r.params", where.params), ("r.data", where.data)):
        if document is not None:
            clauses.append(f"{column} @> %s::jsonb")
            values.append(Jsonb(dict(document)))
    if where.since is not None:
        clauses.append(f"{_TIMES[where.time]} >= %s")
        values.append(where.since)
    if where.until is not None:
        clauses.append(f"{_TIMES[where.time]} < %s")
        values.append(where.until)
    if where.after is not None:
        clauses.append("r.id > %s")
        values.append(where.after)
    if where.before is not None:
        clauses.append("r.id < %s")
        values.append(where.before)
    return " AND ".join(clauses) or "TRUE", tuple(values), bool(clauses)


def _read_runs(
    connection: Connection[Any], clause: str, values: tuple[Any, ...]
) -> list[Run]:
    rows = connection.execute(
        f"SELECT {_RUN_COLUMNS} FROM job.run AS r {clause}", values
    ).fetchall()
    return [
        Run(
            *(
                *row[:19],
                None if row[19] is None else Holder(row[19], row[20], row[21]),
                *row[22:],
            )
        )
        for row in rows
    ]


def get(connection: Connection[Any], run: int) -> Run | None:
    """Read a run without acquiring a row lock."""
    rows = _read_runs(connection, "WHERE r.id = %s", (run,))
    return rows[0] if rows else None


def hold(connection: Connection[Any], run: int) -> Run | None:
    """Read and lock a run until transaction end, waiting for another holder."""
    rows = _read_runs(connection, "WHERE r.id = %s FOR UPDATE OF r", (run,))
    return rows[0] if rows else None


def try_hold(connection: Connection[Any], run: int) -> Run | None:
    """Read and lock a run, returning None immediately if unknown or locked."""
    rows = _read_runs(connection, "WHERE r.id = %s FOR UPDATE OF r SKIP LOCKED", (run,))
    return rows[0] if rows else None


def runs(
    connection: Connection[Any],
    where: Where,
    *,
    order: Order = "newest",
    limit: int | None = None,
) -> list[Run]:
    """List matching runs; an unfiltered listing requires an explicit limit."""
    _choice("order", order, tuple(_ORDERS))
    _nonnegative("limit", limit)
    predicate, values, filtered = _where(where)
    if not filtered and limit is None:
        raise ValueError("Pass a Where filter or an explicit limit to list runs")
    return _read_runs(
        connection,
        f"WHERE {predicate} ORDER BY {_ORDERS[order]} LIMIT %s",
        (*values, limit),
    )


def pick(connection: Connection[Any], where: Where, *, limit: int) -> list[Run]:
    """Lock the oldest matching runs, skipping locks until the limit is filled."""
    _nonnegative("limit", limit)
    if limit is None:
        raise ValueError("Pass a nonnegative integer for limit")
    predicate, values, filtered = _where(where)
    if not filtered:
        raise ValueError("Pass a Where filter to pick runs")
    return _read_runs(
        connection,
        f"WHERE {predicate} ORDER BY r.id LIMIT %s FOR UPDATE OF r SKIP LOCKED",
        (*values, limit),
    )


def count(
    connection: Connection[Any], where: Where, *, by: Sequence[By] = ()
) -> list[Count]:
    """Count matches by ordered keys, or return exactly one total with no keys."""
    for name in by:
        _choice("by", name, tuple(_GROUPS))
    predicate, values, _ = _where(where)
    groups = [_GROUPS[name] for name in by]
    columns = ", ".join(groups)
    grouping = (
        " GROUP BY "
        + columns
        + " ORDER BY "
        + ", ".join(column + " NULLS FIRST" for column in groups)
        if groups
        else ""
    )
    rows = connection.execute(
        f"SELECT {columns + ', ' if columns else ''}pg_catalog.count(*), "
        "pg_catalog.min(r.queued_at), pg_catalog.max(r.claimed_at), "
        f"pg_catalog.max(r.finished_at) FROM job.run AS r WHERE {predicate}{grouping}",
        values,
    ).fetchall()
    return [Count(tuple(row[: len(by)]), *row[len(by) :]) for row in rows]


def history(
    connection: Connection[Any],
    runs: Sequence[int],
    *,
    names: Sequence[str] | None = None,
    newest: int | None = None,
) -> list[Event]:
    """Read events oldest first, optionally taking the newest named events per run."""
    _nonnegative("newest", newest)
    rows = connection.execute(
        # Ranking inside each run keeps the plan on the run index: ORDER BY id
        # with LIMIT would let the planner walk the whole table by its key.
        "SELECT e.id, e.run, e.record, e.event, e.actor, e.at, e.payload FROM ("
        "SELECT v.id, v.run, v.record, v.event, v.actor, v.at, v.payload, "
        "pg_catalog.row_number() OVER (PARTITION BY v.run ORDER BY v.id DESC) AS age "
        "FROM core.event AS v WHERE v.run = ANY(%s::bigint[]) "
        "AND (%s::text[] IS NULL OR v.event = ANY(%s::text[]))) AS e "
        "WHERE %s::bigint IS NULL OR e.age <= %s::bigint ORDER BY e.id",
        (
            list(runs),
            None if names is None else list(names),
            None if names is None else list(names),
            newest,
            newest,
        ),
    ).fetchall()
    return [Event(*row) for row in rows]


def lane_seconds(
    connection: Connection[Any], executor: str, host: str, window: timedelta
) -> dict[str, float]:
    """Sum each lane's service on this host within a database-timed window."""
    rows = connection.execute(
        "SELECT lane, seconds FROM job.lane_seconds("
        "%s, %s, pg_catalog.statement_timestamp() - %s::interval)",
        (executor, host, window),
    ).fetchall()
    return {lane: float(seconds) for lane, seconds in rows}


def footprints(
    connection: Connection[Any], job_type: str | None = None
) -> list[Footprint]:
    """Read each type and size's total count and retained sample percentiles."""
    rows = connection.execute(
        "SELECT f.job_type, f.size, f.n, pg_catalog.cardinality(f.samples), p.p50, p.p95 "
        "FROM job.footprint AS f CROSS JOIN LATERAL ("
        "SELECT pg_catalog.percentile_cont(0.5) WITHIN GROUP (ORDER BY s.sample) AS p50, "
        "pg_catalog.percentile_cont(0.95) WITHIN GROUP (ORDER BY s.sample) AS p95 "
        "FROM pg_catalog.unnest(f.samples) AS s(sample)) AS p "
        "WHERE (%s::text IS NULL OR f.job_type = %s) ORDER BY f.job_type, f.size",
        (job_type, job_type),
    ).fetchall()
    return [Footprint(*row) for row in rows]
