"""Holder publication, lease updates and management of queued or settled work."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from mcp_dispatch_pg import Holder
from psycopg import Connection

from ._sql import _HOLDER, _grant, _holder, _json, _runs, _scalar
from ._types import Claim, Run


def adopt_cancel(
    connection: Connection[Any], run: int, h: Holder, lease: timedelta
) -> Run | None:
    """Continue an abandoned local cancellation without taking new work."""
    rows = _runs(
        connection,
        f"job.adopt_cancel(%s, {_HOLDER}, %s)",
        (run, *_holder(h), lease),
    )
    return rows[0] if rows else None


def holder_current(connection: Connection[Any], h: Holder) -> bool:
    """Hold the current boot stable for one host publication."""
    row = connection.execute(
        "SELECT 1 FROM core.holder_seen WHERE host=%s AND process=%s "
        "AND boot=%s FOR SHARE",
        _holder(h),
    ).fetchone()
    return row is not None


def holder_beat(connection: Connection[Any], h: Holder) -> bool:
    """Advertise this worker incarnation before selecting dead claims."""
    return bool(_scalar(connection, f"SELECT job._boot({_HOLDER}, true)", _holder(h)))


def renew(connection: Connection[Any], run: int, h: Claim, lease: timedelta) -> bool:
    """Renew only while the run is held by this exact holder incarnation."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.renew(%s, {_HOLDER}, %s::bigint, %s)",
            (run, *_grant(run, h), lease),
        )
    )


def set_deadline(connection: Connection[Any], run: int, at: datetime) -> bool:
    """Application administration across live run transitions."""
    return bool(_scalar(connection, "SELECT job.deadline(%s, %s)", (run, at)))


def deadline(connection: Connection[Any], run: int, at: datetime, h: Claim) -> bool:
    """Require the captured, live grant when a worker sets its deadline."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.deadline(%s, %s, {_HOLDER}, %s::bigint)",
            (run, at, *_grant(run, h)),
        )
    )


def yield_run(
    connection: Connection[Any],
    run: int,
    h: Claim,
    due_at: datetime | None = None,
) -> bool:
    """Give a running run back to the queue, optionally delaying its next claim."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.yield(%s, {_HOLDER}, %s::bigint, %s)",
            (run, *_grant(run, h), due_at),
        )
    )


def wake(connection: Connection[Any], run: int, due_at: datetime | None = None) -> bool:
    """Requeue a waiting run and clear the condition it was waiting for."""
    return bool(_scalar(connection, "SELECT job.wake(%s, %s)", (run, due_at)))


def cancel(connection: Connection[Any], run: int) -> str | None:
    """Cancel unheld work or ask its running holder to stop, returning its state."""
    value = _scalar(connection, "SELECT job.cancel(%s)", (run,))
    return None if value is None else str(value)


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


def handle_set(connection: Connection[Any], run: int, h: Claim, handle: Any) -> bool:
    """Store and open the executor handle only while held by this holder."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.handle_set(%s, {_HOLDER}, %s::bigint, %s)",
            (run, *_grant(run, h), _json(handle)),
        )
    )


def handle_close(connection: Connection[Any], run: int) -> bool:
    """Close an open executor handle, retaining its contents."""
    return bool(_scalar(connection, "SELECT job.handle_close(%s)", (run,)))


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
