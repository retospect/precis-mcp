"""Claim a pass of job.run work in the caller's transaction.

Only runs surviving the reclaim guard start footprint segments.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from psycopg import Rollback

from precis import jobapi, jobrun
from precis.jobrun import Holder, Run
from precis.workers import claim_holds, claim_pause, state_runs
from precis.workers.claim_gates import Gates
from precis.workers.claim_order import Policy
from precis.workers.claim_runs import Limits, claim_runs
from precis.workers.reclaim_guard import poisoned, readopt


@dataclass(frozen=True)
class Passed:
    """Runs to start, ended poison failures and the claim pass's accounting."""

    runs: list[Run]
    poisoned: list[Run]
    ticks: int
    full: tuple[str, ...]


def _fail_poisoned(connection: Any, run: Run, actor: str, reason: str) -> Run | None:
    """Keep the poison diagnosis only if this exact grant ended the run."""
    grant = run.claim
    with connection.transaction() as savepoint:
        if not claim_holds.current(connection, run.id, grant):
            return None
        jobrun.data_put(connection, run.id, {"failure_class": "infra"})
        jobrun.event(connection, run.id, "job.poisoned", actor, {"reason": reason})
        finished = state_runs.finish(connection, run.id, grant, "failed", error=reason)
        if finished is None:
            raise Rollback(savepoint)
        return finished
    return None


def _readopted(
    connection: Any,
    run: Run,
    *,
    actor: str,
    readoptable: Callable[[Run], str | None] | None,
) -> Run:
    """Refresh the run after confirming that the prior operation is still live."""
    if run.reclaims <= 0 or readoptable is None:
        return run
    found = readoptable(run)
    if found is None or not readopt(connection, run.id, actor=actor, found=found):
        return run
    refreshed = jobrun.get(connection, run.id)
    assert refreshed is not None
    return refreshed


def claim_for_pass(
    connection: Any,
    *,
    executor: str,
    host: str,
    target: str | None,
    holder: Holder,
    lease: timedelta,
    code: str | None,
    limit: int,
    now: datetime,
    types: Collection[str],
    limits: Limits,
    policy: Policy,
    usage: Mapping[str, float],
    ticks: int,
    pause: Literal["none", "record", "record_and_parent"],
    check_requires: bool,
    reclaim: bool,
    reclaim_counts: bool,
    predicted_rss: Callable[[str, str | None, str | None, int], float | None],
    actor: str,
    unavailable: Sequence[int] = (),
    reconsider: Callable[[], Collection[int]] | None = None,
    restarts: Sequence[int] = (),
    unreadable: Sequence[int] = (),
    paused_dead: Sequence[int] = (),
    window: int = 250,
    cap: int | None = None,
    readoptable: Callable[[Run], str | None] | None = None,
) -> Passed:
    """Take eligible runs, fail poisoned reclaims and note the runs to start.

    All reads and writes borrow the caller's transaction without committing.
    Start each pass before locking any resource slot and commit before
    another pass. The node executors use a separate transaction per lane.
    """
    gates = Gates(
        connection,
        executor=executor,
        host=host,
        check_requires=check_requires,
        predicted_rss=predicted_rss,
        now=now,
    )

    def paused(runs: Sequence[Run]) -> Collection[int]:
        if pause == "none":
            return set()
        records = claim_pause.paused_records(connection, runs)
        if pause == "record":
            return records
        return records | claim_pause.paused_parents(connection, runs)

    def recheck(runs: Sequence[Run]) -> Collection[int]:
        if pause == "none" or not jobapi.on_run():
            return paused(runs)
        # The ranking snapshot can predate a committed pause. Read each
        # locked batch once, including fresh served-wait declarations.
        with claim_pause.run_snapshot(connection, runs, fresh=True):
            return paused(runs)

    claimed = claim_runs(
        connection,
        executor=executor,
        host=host,
        target=target,
        holder=holder,
        lease=lease,
        code=code,
        limit=limit,
        now=now,
        types=types,
        limits=limits,
        policy=policy,
        usage=usage,
        ticks=ticks,
        window=window,
        reclaim=reclaim,
        reclaim_counts=reclaim_counts,
        paused=paused,
        recheck=recheck,
        admit=gates.admit,
        refund=gates.refund,
        ready=gates.ready,
        reconsider=reconsider,
        unavailable=unavailable,
        restarts=restarts,
        unreadable=unreadable,
        paused_dead=paused_dead,
        serialize=gates.serialize,
    )
    runs: list[Run] = []
    ended: list[Run] = []
    for run in claimed.runs:
        run = _readopted(connection, run, actor=actor, readoptable=readoptable)
        reason = poisoned(connection, run, cap=cap) if run.reclaims > 0 else None
        if reason is None:
            runs.append(run)
            continue
        finished = _fail_poisoned(connection, run, actor, reason)
        if finished is not None:
            ended.append(finished)
    gates.claimed(runs)
    return Passed(runs, ended, claimed.ticks, claimed.full)
