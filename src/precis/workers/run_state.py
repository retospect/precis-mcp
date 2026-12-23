"""Run transitions through the shared status and metadata helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from psycopg import Connection

from precis import liveness
from precis.jobrun import Claim, Holder
from precis.workers.executors._common import (
    CANCEL_REQUESTED,
    CANCELLED,
    JOB_EVENT_KIND,
    PARKED,
    TERMINAL,
    WAITING,
    append_chunk,
    current_status,
)

if TYPE_CHECKING:
    from precis.store.store import Store


def _holder() -> Holder:
    identity = liveness.worker_identity()
    if any(part is None for part in identity):
        raise RuntimeError("Run transitions require a complete worker identity")
    boot, process, host = identity
    assert boot is not None and process is not None and host is not None
    return Holder(host, process, boot)


def proof(grant: Claim | None) -> Claim:
    """Bind only the captured generation to the current process.

    The application accepts a bare holder on its original first-take API.
    Never fall back to that path when dispatch metadata has lost its grant.
    Generation zero is always refused, including on an initial take.
    """
    owner = _holder()
    if not isinstance(grant, Claim):
        return Claim(0, owner, 0)
    if grant.holder != owner:
        return Claim(grant.run, owner, 0)
    return grant


def current(conn: Connection, run: int, grant: Claim | None) -> bool:
    """Lock a native dispatch for this transaction using the take or poll grant."""
    from precis.workers import claim_holds

    return grant is not None and claim_holds.current(conn, run, proof(grant))


def may_act(store: Store, run: int, grant: Claim | None) -> bool:
    """Check immediately before external work, without holding locks across it."""
    with store.pool.connection() as conn:
        return current(conn, run, grant)


def begin(
    store: Store, run: int, grant: Claim | None
) -> Literal["run", "cancelled", "lost"]:
    """Check a queued callback immediately before starting its in-process work.

    The grant may have expired while another job in this batch was running.
    Close a pending cancellation with the same grant, without entering the plugin.
    Release the transaction before dispatch. All subsequent writes check again.
    """
    with store.pool.connection() as conn:
        if not current(conn, run, grant):
            return "lost"
        if current_status(conn, run) != CANCEL_REQUESTED:
            return "run"
        if not finish(store, run, CANCELLED, grant=grant, conn=conn):
            return "lost"
        append_chunk(
            store, run, JOB_EVENT_KIND, "runner: cancel requested before run", conn=conn
        )
    return "cancelled"


def settle_abandoned_cancels(store: Store, executor: str) -> None:
    """Finish an abandoned cancel only on its own host and executor.

    A running in-process call dies with its worker. A detached launch
    needs the host watch even before the submitter publishes a handle.
    Pick under row locks and ask close to recheck the dead lease there.
    """
    from precis import jobrun
    from precis.workers import sweep_runs
    from precis.workers.services import watched_jobs

    boot, process, host = liveness.worker_identity()
    if boot is None or process is None or host is None:
        return
    with store.pool.connection() as conn:
        if not jobrun.holder_current(conn, Holder(host, process, boot)):
            return
        where = jobrun.Where(
            executor=executor,
            job_type=watched_jobs(executor),
            states=[CANCEL_REQUESTED],
            for_host=host,
            holder_host=host,
            holder_process=process,
            lease="dead",
            handle_open=False,
        )
        sweep_runs.close_runs(
            conn,
            where,
            CANCELLED,
            error=None,
            limit=25,
            keep=lambda run: (
                run.launch_outstanding
                or run.handle is not None
                or not isinstance(run.reserved, Mapping)
                or "hold_ids" not in run.reserved
            ),
        )


def finish(
    store: Store,
    run: int,
    state: str,
    *,
    error: str | None = None,
    summary: str | None = None,
    results: Sequence[Mapping[str, Any]] = (),
    grant: Claim | None = None,
    conn: Connection | None = None,
) -> bool:
    """End a held run in a terminal state, optionally recording its error.

    Callers must expect False when they no longer hold the run.
    """
    if state not in TERMINAL:
        raise ValueError(f"finish requires a terminal state, got {state!r}")
    from precis.workers import state_runs

    if conn is None:
        with store.tx() as owned:
            return finish(
                store,
                run,
                state,
                error=error,
                summary=summary,
                results=results,
                grant=grant,
                conn=owned,
            )
    # The factory's run owns the lane wake.
    ended = state_runs.finish(
        conn,
        run,
        proof(grant),
        state,
        error=error,
        summary=summary,
        results=results,
    )
    return ended is not None


def close(
    store: Store,
    run: int,
    state: str,
    *,
    error: str | None = None,
    expect: Sequence[str] | None = None,
    force: bool = False,
    conn: Connection | None = None,
) -> bool:
    """End a run the caller does not hold, optionally recording its error.

    Callers must expect False when the run is not in a state that allows it.
    """
    if state not in TERMINAL:
        raise ValueError(f"close requires a terminal state, got {state!r}")
    from precis.workers import state_runs

    if conn is None:
        with store.tx() as owned:
            return close(
                store,
                run,
                state,
                error=error,
                expect=expect,
                force=force,
                conn=owned,
            )
    ended = state_runs.close(conn, run, state, error=error, expect=expect, force=force)
    return ended is not None


def wake(store: Store, run: int, *, conn: Connection | None = None) -> bool:
    """Requeue a waiting run.

    Callers must expect False when the run is not in a state that allows it.
    """
    from precis.workers import state_runs

    if conn is None:
        with store.tx() as owned:
            return wake(store, run, conn=owned)
    return state_runs.wake(conn, run)


def cancel(store: Store, run: int, *, conn: Connection | None = None) -> str | None:
    """Ask a run to stop, returning the state it is in afterwards."""
    from precis.workers import state_runs

    if conn is None:
        with store.tx() as owned:
            return cancel(store, run, conn=owned)
    return state_runs.cancel(conn, run)


def give_back(
    store: Store,
    run: int,
    *,
    grant: Claim | None = None,
    conn: Connection | None = None,
) -> bool:
    """Return a held run to the queue with a yielded status.

    Callers must expect False when they no longer hold the run.
    """
    from precis.workers import state_runs

    if conn is None:
        with store.tx() as owned:
            return give_back(store, run, grant=grant, conn=owned)
    return state_runs.give_back(conn, run, proof(grant))


@dataclass(frozen=True, slots=True)
class Parking:
    """A waiting state and the condition that returns this job to the queue."""

    state: str
    wake: dict | None = None

    def due_at(self) -> datetime | None:
        """Only native runs need the timestamp from an at-time wake."""
        wake = self.wake
        if wake is not None and wake.get("kind") == "at_time":
            return datetime.fromtimestamp(wake["payload"]["ts"], UTC)
        return None


def park(
    store: Store,
    run: int,
    request: Parking,
    *,
    grant: Claim | None = None,
    conn: Connection | None = None,
) -> bool:
    """Park a held run. Refuse a stale owner without changing its wake."""
    state = request.state
    if state not in WAITING and state != PARKED:
        raise ValueError(f"park requires a waiting state, got {state!r}")
    from precis.workers import state_runs

    if conn is None:
        with store.tx() as owned:
            return park(store, run, request, grant=grant, conn=owned)
    return state_runs.park(
        conn, run, proof(grant), state, wake=request.wake, due_at=request.due_at()
    )
