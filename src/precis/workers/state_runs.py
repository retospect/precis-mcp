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
    measured = job_footprint.take(run)
    footprint = {
        key: measured[key]
        for key in ("ru_maxrss_mb", "cpu_s")
        if measured.get(key) is not None
    }
    try:
        with connection.transaction():
            if state == "succeeded":
                for result in results:
                    jobrun.result(
                        connection, run, holder, actor=jobapi.WORKER_ACTOR, **result
                    )
            if not jobrun.finish(
                connection, run, holder, state, error, summary, footprint or None
            ):
                raise _FinishLost
    except _FinishLost:
        return None
    _refund(connection, run)
    return jobrun.get(connection, run)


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
    if not jobrun.close(
        connection, run, state, error, None if expect is None else list(expect), force
    ):
        return None
    _refund(connection, run)
    return jobrun.get(connection, run)


def cancel(connection: Connection[Any], run: int) -> str | None:
    """Return the cancellation state, refunding only immediately cancelled work."""
    state = jobrun.cancel(connection, run)
    if state == "cancelled":
        _refund(connection, run)
    return state
