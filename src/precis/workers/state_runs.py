"""Change job.run state and refund reservations in the caller's transaction.

Every operation borrows the supplied transaction; nothing commits here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from psycopg import Connection

from precis import jobapi, jobrun
from precis.jobrun import Holder, Run
from precis.utils import job_footprint
from precis.workers.executors._common import release_resource_slots


class _FinishLost(Exception):
    """Roll back pending results when the holder cannot finish the run."""


def _refund(connection: Connection[Any], run: int) -> None:
    """Clear the reservation once and return any recorded resource slots."""
    reserved = jobrun.unreserve(connection, run)
    if not isinstance(reserved, Mapping):
        return
    host = reserved.get("host")
    slots = reserved.get("slots")
    if host and isinstance(slots, Mapping) and slots:
        release_resource_slots(connection, str(host), dict(slots))


def _wake_lane(connection: Connection[Any], run: Run | None) -> None:
    """Wake only a lane actually freed; unsupported timer edits refuse atomically."""
    from precis.plans import lanes

    if run is not None and run.job_type == "run_slice":
        lane = lanes.execution_lane(run, native=True)
        if lane:
            lanes.wake_lane_waiter(connection, lane)


def finish(
    connection: Connection[Any],
    run: int,
    holder: Holder,
    state: str,
    *,
    error: str | None = None,
    summary: str | None = None,
    results: Sequence[Mapping[str, Any]] = (),
) -> Run | None:
    """Write successful results and finish atomically, then refund the run.

    Results must precede finish while the run is held. A rejected finish
    rolls back the savepoint so no result survives without its success.
    """
    try:
        with connection.transaction():
            held = jobrun.hold(connection, run)
            if (
                held is not None
                and held.state in {"running", "cancel_requested"}
                and held.claimed_by == holder
            ):
                # Refuse an unavailable timer write before draining local usage.
                _wake_lane(connection, held)
            measured = job_footprint.take(run)
            footprint = {
                key: measured[key]
                for key in ("ru_maxrss_mb", "cpu_s")
                if measured.get(key) is not None
            }
            if state == "succeeded":
                for result in results:
                    jobrun.result(
                        connection, run, holder, actor=jobapi.WORKER_ACTOR, **result
                    )
            if not jobrun.finish(
                connection, run, holder, state, error, summary, footprint or None
            ):
                raise _FinishLost
            _refund(connection, run)
            ended = jobrun.get(connection, run)
    except _FinishLost:
        return None
    return ended


def give_back(
    connection: Connection[Any],
    run: int,
    holder: Holder,
    *,
    due_at: datetime | None = None,
) -> bool:
    """Fold the local segment and refund work successfully yielded by its holder."""
    job_footprint.fold(run)
    changed = jobrun.yield_run(connection, run, holder, due_at)
    if changed:
        _refund(connection, run)
    return changed


def park(
    connection: Connection[Any],
    run: int,
    holder: Holder,
    state: str,
    *,
    wake: Mapping[str, Any] | None = None,
    due_at: datetime | None = None,
) -> bool:
    """Fold the local segment and refund work successfully parked by its holder."""
    job_footprint.fold(run)
    changed = jobrun.wait(connection, run, holder, state, wake, due_at)
    if changed:
        _refund(connection, run)
    return changed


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
        if not jobrun.close(
            connection,
            run,
            state,
            error,
            None if expect is None else list(expect),
            force,
        ):
            return None
        if before is not None and before.state not in jobrun.TERMINAL:
            _wake_lane(connection, before)
        _refund(connection, run)
        return jobrun.get(connection, run)


def cancel(connection: Connection[Any], run: int) -> str | None:
    """Return the cancellation state, refunding only immediately cancelled work."""
    with connection.transaction():
        before = jobrun.hold(connection, run)
        state = jobrun.cancel(connection, run)
        if state == "cancelled":
            if before is not None and before.state not in jobrun.TERMINAL:
                _wake_lane(connection, before)
            _refund(connection, run)
        return state
