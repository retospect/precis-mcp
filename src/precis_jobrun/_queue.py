"""Queue intake, selection and the initial lease on a caller-owned transaction."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from mcp_dispatch_pg import Holder
from psycopg import Connection
from psycopg.types.json import Jsonb

from ._predicates import NATIVE, keep_active
from ._predicates import _nonnegative as nonnegative
from ._rows import _RUN_COLUMNS, decode
from ._sql import _HOLDER, _holder, _json, _runs
from ._types import Run


def _read_runs(
    connection: Connection[Any], clause: str, values: tuple[Any, ...]
) -> list[Run]:
    rows = connection.execute(
        f"SELECT {_RUN_COLUMNS} FROM job.run AS r {clause}", values
    ).fetchall()
    return decode(rows)


@dataclass(frozen=True, slots=True, kw_only=True)
class Submission:
    """All values of a new queue attempt, including its initial owner."""

    job_type: str
    executor: str
    actor: str
    params: Any = None
    origin: str = "background"
    prio: int = 5
    idem_key: str | None = None
    parent: int | None = None
    due_at: datetime | None = None
    thing: bool = False
    title: str | None = None
    text: str | None = None
    target_host: str | None = None
    requires: Any = None
    share_key: str | None = None
    score: float | None = None
    deadline: datetime | None = None
    data: Any = None


def put(connection: Connection[Any], request: Submission) -> tuple[int, bool]:
    """Enqueue a run, returning its number and whether it was created.

    Omitted or None params serialize as an empty object. Other None JSON
    arguments select SQL NULL. A null due time selects statement time.
    """
    row = connection.execute(
        "SELECT * FROM job.put(%s, %s, %s, %s, %s, %s::smallint, %s, %s, %s, "
        "%s, %s, %s, %s, %s, %s, %s::real, %s, %s)",
        (
            request.job_type,
            request.executor,
            request.actor,
            Jsonb({} if request.params is None else request.params),
            request.origin,
            request.prio,
            request.idem_key,
            request.parent,
            request.due_at,
            request.thing,
            request.title,
            request.text,
            request.target_host,
            _json(request.requires),
            request.share_key,
            request.score,
            request.deadline,
            _json(request.data),
        ),
    ).fetchone()
    assert row is not None
    return int(row[0]), bool(row[1])


@dataclass(frozen=True, slots=True, kw_only=True)
class Search:
    """The executor, placement, type filter and reclaim policy for one poll."""

    executor: str
    host: str
    only_types: list[str] | None = None
    not_types: list[str] | None = None
    reclaim: bool = True


def candidates(connection: Connection[Any], n: int, request: Search) -> list[Run]:
    """Lock up to n eligible runs in default queue order, skipping locked rows."""
    return _runs(
        connection,
        "job.candidates(%s, %s, %s, %s, %s, %s)",
        (
            request.executor,
            request.host,
            n,
            request.only_types,
            request.not_types,
            request.reclaim,
        ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Selection:
    """Lock a ranked set for one target. A null host permits only unpinned work."""

    executor: str
    host: str | None
    reclaim: bool = True


def lock(
    connection: Connection[Any], runs: list[int], n: int, request: Selection
) -> list[Run]:
    """Lock eligible distinct runs in the caller's first occurrence order."""
    return _runs(
        connection,
        "job.lock(%s, %s, %s, %s, %s)",
        (runs, request.executor, request.host, n, request.reclaim),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class InitialLease:
    """Bind the initial holder and reservation together."""

    holder: Holder
    lease: timedelta
    reserved: Any = None
    code: str | None = None


def take(connection: Connection[Any], run: int, request: InitialLease) -> Run | None:
    """Stamp an eligible run and register this holder in the same transaction.

    ``reserved`` replaces what the row held. On a reclaim the dead claim's
    reservation is in the ``Run`` that ``candidates`` or ``lock`` returned;
    settle it before taking the run.
    """
    rows = _runs(
        connection,
        f"job.take(%s, {_HOLDER}, %s, %s, %s)",
        (
            run,
            *_holder(request.holder),
            request.lease,
            _json(request.reserved),
            request.code,
        ),
    )
    return rows[0] if rows else None


@dataclass(frozen=True, slots=True, kw_only=True)
class Restart:
    """One restart scan with its excluded inactive runs."""

    executor: str
    host: str | None
    only_types: Sequence[str]
    skip_inactive: Sequence[int] = ()
    exclude_ids: Sequence[int] = ()


def reclaimable(connection: Connection[Any], limit: int, request: Restart) -> list[Run]:
    """Lock dead runs for ordinary restart, leaving tracked launches to watchers.

    Apply the launch filter before LIMIT or the oldest unresolved child can
    starve every subsequent claim. Keep the same eligibility, hold and host
    predicates as candidates. A legacy handle without a renewable reservation
    still uses the original restart path.
    """
    nonnegative("limit", limit)
    if limit is None:
        raise ValueError("Pass a nonnegative integer for limit")
    return _read_runs(
        connection,
        f"""
        WHERE r.executor = %s AND r.state = 'running'
          AND (r.target_host IS NULL OR r.target_host = %s)
          AND r.job_type = ANY(%s::text[])
          AND NOT r.id = ANY(%s::bigint[])
          AND {keep_active(NATIVE)}
          AND job._claimable(r.state, r.due_at, r.claimed_by, r.lease_until, true)
          AND NOT job._hold_blocks(r.state, r.handle_open, r.parent, r.record, r.data)
          AND NOT (
            (pg_catalog.jsonb_typeof(r.reserved) = 'object'
             AND r.reserved ? 'hold_ids') IS TRUE
            AND (r.handle_open IS TRUE OR r.data ->> 'submit_attempt' IS NOT NULL
                 OR (r.executor = 'ssh_node' AND
                     pg_catalog.jsonb_typeof(r.data -> 'footprint_req') IS DISTINCT FROM 'object')
                 OR r.data ->> 'submit_started_at' IS NOT NULL)
          )
        ORDER BY r.id LIMIT %s FOR UPDATE OF r SKIP LOCKED
        """,
        (
            request.executor,
            request.host,
            list(request.only_types),
            list(request.exclude_ids),
            list(request.skip_inactive),
            limit,
        ),
    )
