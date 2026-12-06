"""Pick bounded run batches and change state in the caller's transaction.

Predicates that depend on documents or children are checked after picking,
so the limit bounds candidates examined as well as writes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from psycopg import Connection

from precis import jobrun
from precis.jobrun import TERMINAL, Run, Where
from precis.workers import state_runs


def close_runs(
    connection: Connection[Any],
    where: Where,
    state: str,
    *,
    error: str | None,
    limit: int,
    force: bool = False,
    keep: Callable[[Run], bool] | None = None,
) -> list[Run]:
    """Close picked runs unless kept, returning successful writes oldest first."""
    changed: list[Run] = []
    for run in jobrun.pick(connection, where, limit=limit):
        if keep is not None and keep(run):
            continue
        closed = state_runs.close(
            connection, run.id, state, error=error, expect=[run.state], force=force
        )
        if closed is not None:
            changed.append(closed)
    return changed


def wake_runs(
    connection: Connection[Any],
    where: Where,
    *,
    limit: int,
    ready: Callable[[Run], bool] | None = None,
) -> list[Run]:
    """Wake ready picked runs, returning successful writes oldest first."""
    changed: list[Run] = []
    for run in jobrun.pick(connection, where, limit=limit):
        if ready is not None and not ready(run):
            continue
        if state_runs.wake(connection, run.id):
            woken = jobrun.get(connection, run.id)
            if woken is not None:
                changed.append(woken)
    return changed


def wake_due(connection: Connection[Any], *, now: datetime, limit: int) -> list[Run]:
    """Wake at-time waiters whose due time is before now."""
    return wake_runs(
        connection,
        Where(states=["waiting_time"], wake_kind="at_time", time="due_at", until=now),
        limit=limit,
    )


def wake_children_done(
    connection: Connection[Any], *, now: datetime, limit: int
) -> list[Run]:
    """Wake child waiters only when every named child exists and is terminal."""

    def ready(run: Run) -> bool:
        if not isinstance(run.wake, Mapping):
            return False
        payload = run.wake.get("payload")
        if not isinstance(payload, Mapping):
            return False
        children = payload.get("child_job_ids")
        if not isinstance(children, list) or not children:
            return False
        if any(type(child) is not int for child in children):
            return False
        # A run id outside the signed bigint range cannot name an existing child.
        if any(not -(2**63) <= child < 2**63 for child in children):
            return False
        ended = jobrun.runs(connection, Where(ids=children, states=TERMINAL))
        return {child.id for child in ended} == set(children)

    return wake_runs(
        connection,
        Where(states=["waiting_children"], wake_kind="children_done"),
        limit=limit,
        ready=ready,
    )


def wake_children_overdue(
    connection: Connection[Any], *, now: datetime, limit: int
) -> list[Run]:
    """Wake child waiters whose numeric wake deadline is at or before now."""

    def ready(run: Run) -> bool:
        if not isinstance(run.data, Mapping):
            return False
        deadline = run.data.get("wake_deadline")
        return (
            isinstance(deadline, (int, float))
            and not isinstance(deadline, bool)
            and deadline <= now.timestamp()
        )

    return wake_runs(
        connection,
        Where(states=["waiting_children"], wake_kind="children_done"),
        limit=limit,
        ready=ready,
    )


def fail_dead_leases(
    connection: Connection[Any], *, now: datetime, limit: int, error: str
) -> list[Run]:
    """Fail running work with dead leases under the state's lease checks."""
    return close_runs(
        connection,
        Where(states=["running"], lease="dead"),
        "failed",
        error=error,
        limit=limit,
        force=False,
    )
