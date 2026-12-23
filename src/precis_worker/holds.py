"""Validate, attach and return a claim's debit under its run lock.

A structured debit is settled only by deleting its own holds. Check the
ledger before treating older plain receipts as credits. The run lock
serializes attachment and sweep even when a caller preflights a batch.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from psycopg import Connection

from precis_jobrun import Holder, Run, slots

__all__ = ["attach", "readable", "refund", "unreadable", "verified"]


def _valid_receipt(reserved: Any) -> bool:
    """A malformed receipt can never be used to mint credit or delete a hold."""
    if not isinstance(reserved, Mapping):
        return True  # Old application metadata without a resource reservation.
    units = reserved.get("slots")
    host = reserved.get("host")
    if "hold_ids" not in reserved and (
        not host or not isinstance(units, Mapping) or not units
    ):
        # A legacy non-ledger value has no refundable rows or hold identity.
        # Neither the release nor the lock path may issue SQL for this value.
        return True
    if not isinstance(host, str) or not isinstance(units, Mapping):
        return False
    if not slots.valid_debit(host, units):
        return False
    if "hold_ids" not in reserved:
        return True
    ids = reserved["hold_ids"]
    return (
        isinstance(ids, list)
        and len(ids) == len(units)
        and all(type(i) is int and 0 < i < 2**63 for i in ids)
        and len(set(ids)) == len(ids)
    )


def readable(run: Run) -> bool:
    """A structured debit without its IDs must never fall back to a plain refund."""
    if not _valid_receipt(run.reserved):
        return False
    return not (
        isinstance(run.reserved, Mapping)
        and "hold_ids" not in run.reserved
        # A queued legacy debit can predate the first structured claim.
        and (run.started_at is not None or run.claim_generation > 0)
        and isinstance(run.data, Mapping)
        and isinstance(run.data.get("footprint_req"), Mapping)
    )


def unreadable(connection: Connection[Any], runs: Sequence[Run]) -> set[int]:
    """A plain receipt must agree with the ledger even if job data was lost."""
    invalid: set[int] = set()
    plain: list[int] = []
    for run in runs:
        if not readable(run):
            invalid.add(run.id)
        elif isinstance(run.reserved, Mapping):
            if "hold_ids" not in run.reserved:
                plain.append(run.id)
        elif run.claim_generation > 0 or run.started_at is not None:
            # A taken run can lose both the entire receipt and its footprint.
            plain.append(run.id)
    return invalid | slots.held_claims(connection, plain)


def _matching_holds(
    connection: Connection[Any], number: int, reserved: Mapping[str, Any]
) -> bool:
    """Lock each surviving row and require a distinct, receipted dimension.

    An earlier sweep may have deleted part of the original set. A remaining
    charge must still have its original ID, host, resource and amount.
    """
    rows = connection.execute(
        "SELECT id,host,resource,units FROM resource_slot_holds "
        "WHERE holder=%s ORDER BY id FOR UPDATE",
        (slots.claim_holder(number),),
    ).fetchall()
    ids = set(reserved["hold_ids"])
    units = reserved["slots"]
    if len({resource for _, _, resource, _ in rows}) != len(rows):
        return False
    return all(
        ident in ids and host == reserved["host"] and units.get(resource) == amount
        for ident, host, resource, amount in rows
    )


def verified(connection: Connection[Any], run: Run) -> bool:
    """Check again while holding the run, before clearing its receipt."""
    if unreadable(connection, (run,)):
        return False
    if isinstance(run.reserved, Mapping) and "hold_ids" in run.reserved:
        return _matching_holds(connection, run.id, run.reserved)
    return True


def attach(
    connection: Connection[Any],
    run: int,
    reserved: Mapping[str, Any],
    holder: Holder,
    lease: timedelta,
) -> dict[str, Any]:
    """Bind all already granted units to this worker and lease."""
    host = reserved["host"]
    if lease <= timedelta() or not reserved["slots"] or host != holder.host:
        raise ValueError("A local reservation requires capacity and a positive lease")
    ids = [
        slots.insert_hold(
            connection,
            slots.HoldRequest(
                host=host,
                resource=resource,
                units=amount,
                holder=slots.claim_holder(run),
                ttl_s=lease.total_seconds() + slots.TTL_MARGIN_S,
                holder_host=holder.host,
                process=holder.process,
                boot=holder.boot,
            ),
        )
        for resource, amount in slots.lock_order(reserved["slots"])
    ]
    return {**reserved, "hold_ids": ids}


def refund(
    connection: Connection[Any],
    run: int,
    reserved: Any,
    *,
    absent: frozenset[str] = frozenset(),
) -> None:
    """Return only the units this run still owns, using the original hold ids."""
    if not isinstance(reserved, Mapping) or not _valid_receipt(reserved):
        return
    host = reserved.get("host")
    units = reserved.get("slots")
    if not host or not isinstance(units, Mapping) or not units:
        return
    if "hold_ids" in reserved:
        # A previous sweep may already have returned some of the units.
        if not _matching_holds(connection, run, reserved):
            return
        rows = connection.execute(
            "DELETE FROM resource_slot_holds "
            "WHERE host=%s AND holder=%s AND id=ANY(%s) RETURNING resource, units",
            (host, slots.claim_holder(run), reserved["hold_ids"]),
        ).fetchall()
        units = dict(rows)
    elif slots.held_claims(connection, (run,)):
        return
    slots.release_resource_slots(
        connection, str(host), {k: v for k, v in units.items() if k not in absent}
    )
