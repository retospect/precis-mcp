"""Publish, finish and return the original reservation as one operation.

The caller supplies the transaction and captures its grant at take. A
returned receipt is still provisional until that transaction commits.
Application-only lane wakes and local measurements stay with the caller.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from psycopg import Connection

import precis_jobrun as jobs

from . import grants, holds

__all__ = ["Effects", "Outcome", "Settled", "finish", "suspend"]


@dataclass(frozen=True, slots=True)
class Outcome:
    """One requested terminal change, with provisional outputs on success."""

    completion: jobs.Completion
    outputs: tuple[jobs.Output, ...] = ()


@dataclass(frozen=True, slots=True)
class Effects:
    """Optional caller accounting for a terminal transition."""

    prepare: Callable[[Connection[Any], jobs.Run], dict[str, float] | None] | None = (
        None
    )
    superseded: Callable[[int], object] | None = None


@dataclass(frozen=True, slots=True)
class Settled:
    """The terminal row and exact IDs to confirm after an uncertain commit."""

    run: jobs.Run
    ids: tuple[int, ...]


class _Lost(Exception):
    """Roll back every write if a state change loses its reservation."""


def _owned(
    connection: Connection[Any],
    grant: jobs.Claim,
    superseded: Callable[[int], object] | None,
) -> jobs.Run | None:
    held = jobs.hold(connection, grant.run)
    if held is None:
        return None
    if held.claimed_by is not None and held.claimed_by != grant.holder:
        # Only drain a segment for a different owner. A later generation in
        # this same process may already be recording its own measurements.
        if superseded is not None:
            superseded(held.id)
        return None
    if held.state not in {"running", "cancel_requested"} or held.child_outstanding:
        return None
    return held if grants.authorized(connection, held, grant) else None


def _settle(connection: Connection[Any], held: jobs.Run) -> None:
    """Check the original physical reservation after the state transition."""
    if not grants.intact(connection, held):
        raise _Lost
    holds.refund(connection, held.id, jobs.unreserve(connection, held.id))


def _publish(
    connection: Connection[Any], held: jobs.Run, grant: jobs.Claim, request: Outcome
) -> tuple[int, ...]:
    if request.completion.state != "succeeded":
        return ()
    ids = []
    for output in request.outputs:
        written = jobs.result(connection, held.id, grant, output)
        if (
            type(written) is not int
            or not 0 < written < 2**63
            or not grants.intact(connection, held)
        ):
            raise _Lost
        ids.append(written)
    return tuple(ids)


def finish(
    connection: Connection[Any],
    number: int,
    grant: jobs.Claim,
    request: Outcome,
    effects: Effects = Effects(),
) -> Settled | None:
    """Use one savepoint for all outputs, caller effects, the transition and refund."""
    if not grants.valid_grant(number, grant):
        return None
    try:
        with connection.transaction():
            held = _owned(connection, grant, effects.superseded)
            if held is None:
                return None
            completion = request.completion
            if effects.prepare is not None:
                measured = effects.prepare(connection, held)
                if not grants.intact(connection, held):
                    raise _Lost
                completion = replace(completion, footprint=measured)
            ids = _publish(connection, held, grant, request)
            if not jobs.finish(connection, number, grant, completion):
                raise _Lost
            _settle(connection, held)
            ended = jobs.get(connection, number)
            if ended is None:
                raise _Lost
            return Settled(ended, ids)
    except _Lost:
        return None


def suspend(
    connection: Connection[Any],
    number: int,
    grant: jobs.Claim,
    request: jobs.Wait | datetime | None,
    fold: Callable[[int], None],
) -> bool:
    """Park on a condition or yield until the supplied time. Return only a live debit."""
    if not grants.valid_grant(number, grant):
        return False
    try:
        with connection.transaction():
            held = _owned(connection, grant, fold)
            if held is None:
                return False
            fold(number)
            changed = (
                jobs.wait(connection, number, grant, request)
                if isinstance(request, jobs.Wait)
                else jobs.yield_run(connection, number, grant, request)
            )
            if not changed:
                return False
            _settle(connection, held)
            return True
    except _Lost:
        return False
