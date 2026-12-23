"""Verify the grant and its physical holds in one caller-owned transaction.

Lock the run first. Check the original hold set, then boot and time, so
a lock wait never revives a lost reservation. Take, renewal and transfer
roll back both the lease and all hold updates on a partial failure.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from psycopg import Connection

import precis_jobrun as jobrun
from precis_jobrun import Holder, slots, valid_claim

from .holds import verified

__all__ = [
    "authorized",
    "current",
    "intact",
    "renew",
    "take_renewable",
    "takeover",
    "valid_grant",
]


def valid_grant(number: int, grant: jobrun.Claim) -> bool:
    """Reject missing or ill-typed dispatch identity before any database work."""
    return type(number) is int and valid_claim(grant) and grant.run == number


def current(connection: Connection[Any], number: int, grant: jobrun.Claim) -> bool:
    """Lock a worker's complete reservation before checking its lease."""
    if not valid_grant(number, grant):
        return False
    run = jobrun.hold(connection, number)
    return run is not None and authorized(connection, run, grant)


def authorized(
    connection: Connection[Any], run: jobrun.Run, grant: jobrun.Claim
) -> bool:
    """Verify ownership and the live reservation while holding the run."""
    return (
        valid_grant(run.id, grant)
        and run.claimed_by == grant.holder
        and _proof(connection, run, grant) is not None
    )


class _Lost(Exception):
    """Rollback the claim write if its reservation changed or expired."""


def _hold_rows(
    connection: Connection[Any], run: jobrun.Run
) -> list[tuple[int, str, int, datetime]] | None:
    """Lock the exact hold set in ID order and compare every dimension."""
    if run.missing_launch_data or not verified(connection, run):
        return None
    reserved = run.reserved
    if not isinstance(reserved, Mapping) or "hold_ids" not in reserved:
        return (
            None
            if isinstance(run.data, Mapping)
            and isinstance(run.data.get("footprint_req"), Mapping)
            else []
        )
    holder = run.claimed_by
    ids = reserved["hold_ids"]
    units = reserved.get("slots")
    if (
        holder is None
        or reserved.get("host") != holder.host
        or not isinstance(ids, list)
        or not isinstance(units, dict)
    ):
        return None
    return _locked_rows(connection, run.id, holder, ids, units)


def _locked_rows(
    connection: Connection[Any],
    number: int,
    holder: Holder,
    ids: list[int],
    units: dict[str, int],
) -> list[tuple[int, str, int, datetime]] | None:
    rows: list[tuple[int, str, int, datetime]] = connection.execute(
        "SELECT id,resource,units,expires_at FROM resource_slot_holds "
        "WHERE id=ANY(%s) AND host=%s AND holder=%s "
        "AND holder_host=%s AND holder_process=%s AND holder_boot_id=%s "
        "ORDER BY id FOR UPDATE",
        (
            ids,
            holder.host,
            slots.claim_holder(number),
            holder.host,
            holder.process,
            holder.boot,
        ),
    ).fetchall()
    if (
        len(rows) != len(ids)
        or len(rows) != len(units)
        or {r[1]: r[2] for r in rows} != units
    ):
        return None
    return rows


def _proof(
    connection: Connection[Any], run: jobrun.Run, grant: jobrun.Claim | None = None
) -> list[int] | None:
    """Check time after waiting on holds and, for protected writes, the boot."""
    rows = _hold_rows(connection, run)
    if rows is None or (
        grant is not None and not jobrun.owns(connection, run.id, grant)
    ):
        return None
    if not rows:
        return []
    now = connection.execute("SELECT clock_timestamp()").fetchone()
    assert now is not None
    return [r[0] for r in rows] if all(r[3] > now[0] for r in rows) else None


def intact(connection: Connection[Any], run: jobrun.Run) -> bool:
    """Check all claim-owned holds under the locked run before doing work."""
    return _proof(connection, run) is not None


def _extend(connection: Connection[Any], fresh: jobrun.Run, ids: list[int]) -> None:
    if not ids:
        return
    holder = fresh.claimed_by
    assert holder is not None and fresh.lease_until is not None
    changed = connection.execute(
        "UPDATE resource_slot_holds SET holder_host=%s,holder_process=%s,"
        "holder_boot_id=%s,expires_at=%s "
        "WHERE id=ANY(%s) AND expires_at>clock_timestamp() RETURNING id",
        (
            holder.host,
            holder.process,
            holder.boot,
            fresh.lease_until + timedelta(seconds=slots.TTL_MARGIN_S),
            ids,
        ),
    ).fetchall()
    if len(changed) != len(ids):
        raise _Lost


def take_renewable(
    connection: Connection[Any], number: int, request: jobrun.InitialLease
) -> jobrun.Run | None:
    """Bind the physical deadlines to the granted lease after a possible wait.

    On loss, roll back the take and every deadline update. The caller still
    owns the original debit and returns it through the ordinary refused path.
    """
    try:
        with connection.transaction():
            taken = jobrun.take(connection, number, request)
            if taken is None:
                return None
            ids = _proof(connection, taken, taken.claim)
            if not ids:
                raise _Lost
            _extend(connection, taken, ids)
            return taken
    except _Lost:
        return None


def renew(
    connection: Connection[Any],
    number: int,
    holder: jobrun.Claim,
    lease: timedelta,
) -> bool:
    """Extend the run lease and all its associated holds or neither."""
    if not valid_grant(number, holder):
        return False
    try:
        with connection.transaction():
            run = jobrun.hold(connection, number)
            if run is None or run.claimed_by != holder.holder or lease <= timedelta():
                return False
            ids = _proof(connection, run)
            if ids is None or not jobrun.renew(connection, number, holder, lease):
                return False
            if ids:
                fresh = jobrun.get(connection, number)
                assert fresh is not None
                _extend(connection, fresh, ids)
            return True
    except _Lost:
        return False


def takeover(
    connection: Connection[Any], locked: jobrun.Run, holder: Holder, lease: timedelta
) -> jobrun.Run | None:
    """Transfer a locked detached run and the original debit to a new boot."""
    try:
        with connection.transaction():
            ids = _proof(connection, locked)
            if ids is None or (ids and locked.reserved["host"] != holder.host):
                return None
            if locked.state == "cancel_requested":
                fresh = jobrun.adopt_cancel(connection, locked.id, holder, lease)
            else:
                request = jobrun.InitialLease(
                    holder=holder,
                    lease=lease,
                    reserved=locked.reserved,
                    code=locked.code,
                )
                fresh = jobrun.take(connection, locked.id, request)
            if fresh is None:
                return None
            _extend(connection, fresh, ids)
            return fresh
    except _Lost:
        return None
