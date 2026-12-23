"""One lease record per todo or gripe: who holds it, a run, a session or a person.

A run lease lives while its run is live and, after the run ends, while its
result is pending or kept back (``job.lease_live``). A session or person lease
lives until its end time. Taking a record another holder leases live returns
that holder's lease untouched unless ``force`` is set (an owner takeover);
the same holder taking again renews its lease and keeps its first take time.

Like the rest of the module, these wrappers borrow the caller's connection
and transaction and commit nothing. The ``claimed-by:`` tag reader that
unions with these rows during the transition lives on the owner side, not here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from psycopg import Connection

Kind = Literal["run", "session", "person"]

_LEASE_SELECT = (
    "l.record, l.kind, l.run, l.holder, l.until, l.why, l.taken_at, l.created_by"
)


@dataclass(frozen=True)
class Lease:
    """One record's lease row."""

    record: int
    kind: str
    run: int | None
    holder: str
    until: datetime | None
    why: str | None
    taken_at: datetime
    created_by: str


@dataclass(frozen=True)
class Taken:
    """The outcome of a take: whether this holder holds it, and the live row."""

    ok: bool
    lease: Lease


@dataclass(frozen=True, slots=True, kw_only=True)
class LeaseRequest:
    """The lease owner, duration and authorized takeover policy."""

    kind: Kind
    holder: str
    actor: str
    run: int | None = None
    until: datetime | None = None
    why: str | None = None
    force: bool = False


def take(connection: Connection[Any], record: int, request: LeaseRequest) -> Taken:
    """Take or renew the record's lease, refusing another holder's live lease.

    A run lease names its run and no end time; a session or person lease names
    a future end time and no run. On a refusal ``lease`` is the live holder's.
    """
    row = connection.execute(
        f"SELECT {_LEASE_SELECT} FROM job.lease_take(%s, %s, %s, %s, %s, %s, %s, %s)"
        " AS l",
        (
            record,
            request.kind,
            request.holder,
            request.actor,
            request.run,
            request.until,
            request.why,
            request.force,
        ),
    ).fetchone()
    assert row is not None
    lease = Lease(*row)
    return Taken(
        ok=(lease.kind, lease.holder, lease.run)
        == (request.kind, request.holder, request.run),
        lease=lease,
    )


def drop(
    connection: Connection[Any],
    record: int,
    run: int | None = None,
    holder: str | None = None,
) -> bool:
    """Drop the record's lease; a run or holder restricts the drop to that one."""
    row = connection.execute(
        "SELECT job.lease_drop(%s, %s, %s)", (record, run, holder)
    ).fetchone()
    assert row is not None
    return bool(row[0])


def live(connection: Connection[Any], records: Sequence[int]) -> dict[int, Lease]:
    """Read the live lease of each listed record that has one."""
    rows = connection.execute(
        f"SELECT {_LEASE_SELECT} FROM job.lease AS l "
        "WHERE l.record = ANY(%s::bigint[]) AND job.lease_live(l) ORDER BY l.record",
        (list(records),),
    ).fetchall()
    return {row[0]: Lease(*row) for row in rows}
