"""Owner holds: a held todo or gripe keeps its runs from being claimed.

``candidates``, ``lock`` and ``take`` skip a run whose own record is held, or
whose parent is held, except a parent hold whose ``wait`` equals the run's
``data.serves_parent_wait`` (the gr738684 exemption: the run that resolves the
wait may run under it). A hold covers runs minted after it and survives
waiting and parked states; releasing it is one delete and leaves run states
untouched. Running runs are never interrupted by a hold.

A hold stops only takes that would start work (``job._hold_blocks``). A
running run with an open handle can still be taken, to resume watching its
existing process; ``held`` tells that taker to stay watch-only and launch
nothing new while the owner is held.

Holding an owner again replaces its reason and wait but keeps its first hold
time, so a hold's age counts from when the owner was first held.
``cancel_queued`` closes the owners' queued, yielded and waiting runs as
cancelled with the reason in ``error``. Wrappers borrow the caller's
transaction and commit nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection


@dataclass(frozen=True)
class Hold:
    """One held owner."""

    owner: int
    reason: str
    wait: str | None
    at: datetime
    created_by: str


def _scalar(connection: Connection[Any], query: str, values: tuple[Any, ...]) -> Any:
    row = connection.execute(query, values).fetchone()
    assert row is not None
    return row[0]


def hold(
    connection: Connection[Any],
    owners: Sequence[int],
    reason: str,
    actor: str,
    wait: str | None = None,
) -> int:
    """Hold the owners, returning how many rows were added or changed."""
    return int(
        _scalar(
            connection,
            "SELECT job.hold(%s::bigint[], %s, %s, %s)",
            (list(owners), reason, actor, wait),
        )
    )


def release(connection: Connection[Any], owners: Sequence[int]) -> int:
    """Release the owners' holds, returning how many were held."""
    return int(_scalar(connection, "SELECT job.release(%s::bigint[])", (list(owners),)))


def cancel_queued(
    connection: Connection[Any], owners: Sequence[int], why: str
) -> list[int]:
    """Cancel the owners' queued, yielded and waiting runs; running runs go on."""
    return list(
        _scalar(
            connection,
            "SELECT job.cancel_queued(%s::bigint[], %s)",
            (list(owners), why),
        )
    )


def holds(connection: Connection[Any], owners: Sequence[int]) -> dict[int, Hold]:
    """Read the hold of each listed owner that is held."""
    rows = connection.execute(
        "SELECT h.owner, h.reason, h.wait, h.at, h.created_by FROM job.owner_hold AS h "
        "WHERE h.owner = ANY(%s::bigint[]) ORDER BY h.owner",
        (list(owners),),
    ).fetchall()
    return {row[0]: Hold(*row) for row in rows}


def held(connection: Connection[Any], runs: Sequence[int]) -> set[int]:
    """Return the listed runs whose owner hold would stop them starting work."""
    rows = connection.execute(
        "SELECT r.id FROM job.run AS r WHERE r.id = ANY(%s::bigint[]) "
        "AND job._owner_held(r.parent, r.record, r.data)",
        (list(runs),),
    ).fetchall()
    return {row[0] for row in rows}
