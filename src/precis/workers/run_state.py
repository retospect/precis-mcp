"""Run transitions through the shared status and metadata helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from psycopg import Connection

from precis.workers.executors._common import (
    PARKED,
    QUEUED,
    TERMINAL,
    WAITING,
    YIELDED,
    _error_meta,
    set_meta,
    set_status,
)

if TYPE_CHECKING:
    from precis.store.store import Store


def finish(
    store: Store,
    run: int,
    state: str,
    *,
    error: str | None = None,
    conn: Connection | None = None,
) -> bool:
    """End a held run in a terminal state, optionally recording its error.

    Callers must expect False when they no longer hold the run.
    """
    if state not in TERMINAL:
        raise ValueError(f"finish requires a terminal state, got {state!r}")
    return _end(store, run, state, error=error, conn=conn)


def close(
    store: Store,
    run: int,
    state: str,
    *,
    error: str | None = None,
    conn: Connection | None = None,
) -> bool:
    """End a run the caller does not hold, optionally recording its error.

    Callers must expect False when the run is not in a state that allows it.
    """
    if state not in TERMINAL:
        raise ValueError(f"close requires a terminal state, got {state!r}")
    return _end(store, run, state, error=error, conn=conn)


def _end(
    store: Store,
    run: int,
    state: str,
    *,
    error: str | None,
    conn: Connection | None,
) -> bool:
    if error is not None:
        if conn is None:
            with store.tx() as owned:
                return _end(store, run, state, error=error, conn=owned)
        set_meta(conn, run, error=_error_meta(error))
    set_status(store, run, state, conn=conn)
    return True


def wake(store: Store, run: int, *, conn: Connection | None = None) -> bool:
    """Requeue a waiting run.

    Callers must expect False when the run is not in a state that allows it.
    """
    set_status(store, run, QUEUED, conn=conn)
    return True


def give_back(store: Store, run: int, *, conn: Connection | None = None) -> bool:
    """Return a held run to the queue with a yielded status.

    Callers must expect False when they no longer hold the run.
    """
    set_status(store, run, YIELDED, conn=conn)
    return True


def park(
    store: Store,
    run: int,
    state: str,
    *,
    wake: dict | None = None,
    conn: Connection | None = None,
) -> bool:
    """Park a held run in a waiting state, optionally recording its wake condition.

    Callers must expect False when they no longer hold the run.
    """
    if state not in WAITING and state != PARKED:
        raise ValueError(f"park requires a waiting state, got {state!r}")
    if wake is not None:
        if conn is None:
            with store.tx() as owned:
                return park(store, run, state, wake=wake, conn=owned)
        set_meta(conn, run, wake_when=wake)
    set_status(store, run, state, conn=conn)
    return True
