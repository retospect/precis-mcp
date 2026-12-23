"""Change job.run state and refund reservations in the caller's transaction.

Every operation borrows the supplied transaction; nothing commits here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from psycopg import Connection

import precis_jobrun as native
from precis import jobapi, jobrun
from precis.jobrun import Run
from precis.utils import job_footprint
from precis.utils.secret_scan import mask_secrets
from precis.workers import claim_holds
from precis_worker import settlement


def _refund(connection: Connection[Any], run: int) -> None:
    """Clear the reservation once and return any recorded resource slots."""
    claim_holds.refund(connection, run, jobrun.unreserve(connection, run))


def _prepare(connection: Connection[Any], held: Run) -> dict[str, float] | None:
    """Return local measurements for settlement of this attempt."""
    measured = job_footprint.take(held.id)
    return {
        key: value
        for key in ("ru_maxrss_mb", "cpu_s")
        if (value := measured.get(key)) is not None
    } or None


def finish(
    connection: Connection[Any],
    run: int,
    holder: jobrun.Claim,
    state: str,
    *,
    error: str | None = None,
    summary: str | None = None,
    results: Sequence[Mapping[str, Any]] = (),
) -> Run | None:
    """Write successful results and finish atomically, then refund the run.

    Results must precede finish while the run is held. A refused result
    or finish rolls back the savepoint and all earlier results.
    """
    if not claim_holds.valid_grant(run, holder):
        return None
    outputs = (
        tuple(native.Output(actor=jobapi.WORKER_ACTOR, **result) for result in results)
        if state == "succeeded"
        else ()
    )
    request = settlement.Outcome(
        native.Completion(
            state=state, error=mask_secrets(error), summary=mask_secrets(summary)
        ),
        outputs,
    )
    receipt = settlement.finish(
        connection,
        run,
        holder,
        request,
        settlement.Effects(prepare=_prepare, superseded=job_footprint.take),
    )
    return None if receipt is None else receipt.run


def give_back(
    connection: Connection[Any],
    run: int,
    holder: jobrun.Claim,
    *,
    due_at: datetime | None = None,
) -> bool:
    """Fold the local segment and refund work successfully yielded by its holder."""
    return settlement.suspend(connection, run, holder, due_at, job_footprint.fold)


def park(
    connection: Connection[Any],
    run: int,
    holder: jobrun.Claim,
    state: str,
    *,
    wake: Mapping[str, Any] | None = None,
    due_at: datetime | None = None,
) -> bool:
    """Fold the local segment and refund work successfully parked by its holder."""
    request = native.Wait(state=state, wake=wake, due_at=due_at)
    return settlement.suspend(connection, run, holder, request, job_footprint.fold)


def wake(
    connection: Connection[Any], run: int, *, due_at: datetime | None = None
) -> bool:
    """Requeue waiting work with the supplied due time."""
    return jobrun.wake(connection, run, due_at)


def close(
    connection: Connection[Any],
    run: int,
    state: str,
    *,
    error: str | None = None,
    expect: Sequence[str] | None = None,
    force: bool = False,
) -> Run | None:
    """Close work under the module's state and lease checks, then refund it."""
    with connection.transaction():
        before = jobrun.hold(connection, run)
        if before is not None and not claim_holds.verified(connection, before):
            return None
        if before is not None and before.child_outstanding and not force:
            return None
        if not jobrun.close(
            connection,
            run,
            state,
            mask_secrets(error),
            None if expect is None else list(expect),
            force,
        ):
            return None
        _refund(connection, run)
        return jobrun.get(connection, run)


def cancel(connection: Connection[Any], run: int) -> str | None:
    """Return the cancellation state, refunding only immediately cancelled work."""
    with connection.transaction():
        before = jobrun.hold(connection, run)
        if (
            before is not None
            and before.state not in {"running", "cancel_requested"}
            and not claim_holds.verified(connection, before)
        ):
            return None
        state = jobrun.cancel(connection, run)
        if state == "cancelled":
            _refund(connection, run)
        return state
