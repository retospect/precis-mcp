"""Pick bounded run batches and change state in the caller's transaction.

Predicates that depend on documents or children are checked after picking.
Page past refusals to fill the write limit, with at most 20 picks per call
to bound transaction work and retained row locks.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from psycopg import Connection

from precis import jobrun
from precis.jobrun import TERMINAL, Run, Where
from precis.workers import state_runs

log = logging.getLogger(__name__)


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
    for _ in range(20):
        page = jobrun.pick(connection, where, limit=limit)
        if not page:
            return changed
        where = replace(where, after=page[-1].id)
        for run in page:
            if keep is not None and keep(run):
                continue
            closed = state_runs.close(
                connection, run.id, state, error=error, expect=[run.state], force=force
            )
            if closed is not None:
                changed.append(closed)
                if len(changed) >= limit:
                    return changed
    log.warning("close_runs stopped after 20 picks")
    return changed


def wake_runs(
    connection: Connection[Any],
    where: Where,
    *,
    limit: int,
    ready: Callable[[Run], bool] | None = None,
    before_wake: Callable[[Run], None] | None = None,
) -> list[Run]:
    """Wake ready picked runs, returning successful writes oldest first."""
    changed: list[Run] = []
    for _ in range(20):
        page = jobrun.pick(connection, where, limit=limit)
        if not page:
            return changed
        where = replace(where, after=page[-1].id)
        for run in page:
            if ready is not None and not ready(run):
                continue
            if before_wake is not None:
                before_wake(run)
            if state_runs.wake(connection, run.id):
                woken = jobrun.get(connection, run.id)
                if woken is not None:
                    changed.append(woken)
                    if len(changed) >= limit:
                        return changed
    log.warning("wake_runs stopped after 20 picks")
    return changed


def wake_due(
    connection: Connection[Any],
    *,
    now: datetime,
    limit: int,
    job_types: Sequence[str] | None = None,
    before_wake: Callable[[Run], None] | None = None,
) -> list[Run]:
    """Wake at-time waiters whose due time is at or before now."""
    return wake_runs(
        connection,
        Where(
            states=["waiting_time"],
            job_type=job_types,
            wake_kind="at_time",
            time="due_at",
            until=now + timedelta(microseconds=1),
        ),
        limit=limit,
        before_wake=before_wake,
    )


def child_ids(run: Run) -> list[int] | None:
    """Distinguish a missing child list from a malformed one before issuing SQL."""
    if not isinstance(run.wake, Mapping):
        return None
    payload = run.wake.get("payload")
    if payload is None:
        return []
    if not isinstance(payload, Mapping):
        return None
    children = payload.get("child_job_ids")
    if children is None:
        return []
    if not isinstance(children, list) or any(
        type(child) is not int or not -(2**63) <= child < 2**63 for child in children
    ):
        return None
    return children


def wake_children_done(
    connection: Connection[Any],
    *,
    now: datetime,
    limit: int,
    job_types: Sequence[str] | None = None,
    before_wake: Callable[[Run], None] | None = None,
    missing_terminal: bool = False,
) -> list[Run]:
    """Wake child waiters only when every named child exists and is terminal."""

    def ready(run: Run) -> bool:
        children = child_ids(run)
        if children is None:
            return False
        if not children:
            return missing_terminal
        if missing_terminal:
            return all(
                child.state in TERMINAL
                for child in jobrun.runs(connection, Where(ids=children))
            )
        ended = jobrun.runs(connection, Where(ids=children, states=TERMINAL))
        return {child.id for child in ended} == set(children)

    return wake_runs(
        connection,
        Where(
            states=["waiting_children"], wake_kind="children_done", job_type=job_types
        ),
        limit=limit,
        ready=ready,
        before_wake=before_wake,
    )


def wake_children_overdue(
    connection: Connection[Any],
    *,
    now: datetime,
    limit: int,
    job_types: Sequence[str] | None = None,
    check: Callable[[Run], bool] | None = None,
    before_wake: Callable[[Run], None] | None = None,
) -> list[Run]:
    """Wake child waiters whose numeric wake deadline is at or before now."""

    def ready(run: Run) -> bool:
        if not isinstance(run.wake, Mapping):
            return False
        deadline = run.wake.get("deadline")
        return (
            isinstance(deadline, (int, float))
            and not isinstance(deadline, bool)
            and deadline <= now.timestamp()
            and (check is None or check(run))
        )

    return wake_runs(
        connection,
        Where(
            states=["waiting_children"], wake_kind="children_done", job_type=job_types
        ),
        limit=limit,
        ready=ready,
        before_wake=before_wake,
    )


def fail_dead_leases(
    connection: Connection[Any],
    *,
    now: datetime,
    limit: int,
    error: str,
    where: Where | None = None,
    state: str = "failed",
    keep: Callable[[Run], bool] | None = None,
) -> list[Run]:
    """Fail running work with dead leases under the state's lease checks."""
    return close_runs(
        connection,
        where or Where(states=["running"], lease="dead"),
        state,
        error=error,
        limit=limit,
        force=False,
        keep=keep,
    )
