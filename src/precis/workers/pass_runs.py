"""Claim a pass of job.run work in the caller's transaction.

Only runs surviving the reclaim guard start footprint segments.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from precis import jobrun
from precis.jobrun import Holder, Run
from precis.workers import claim_pause, state_runs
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
    build_holds: Callable[[], Mapping[int, int | None]],
    predicted_rss: Callable[[str, str | None, str | None, int], float | None],
    actor: str,
    window: int = 250,
    cap: int | None = None,
    readoptable: Callable[[Run], str | None] | None = None,
) -> Passed:
    """Take eligible runs, fail poisoned reclaims and note the runs to start.

    All reads and writes borrow the caller's transaction without committing.
    """
    gates = Gates(
        connection,
        executor=executor,
        host=host,
        check_requires=check_requires,
        build_holds=build_holds,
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
        admit=gates.admit,
        refund=gates.refund,
        serialize=gates.serialize,
    )
    runs: list[Run] = []
    ended: list[Run] = []
    for run in claimed.runs:
        if run.reclaims > 0 and readoptable is not None:
            found = readoptable(run)
            if found is not None and readopt(
                connection, run.id, actor=actor, found=found
            ):
                refreshed = jobrun.get(connection, run.id)
                assert refreshed is not None
                run = refreshed
        reason = poisoned(connection, run, cap=cap) if run.reclaims > 0 else None
        if reason is None:
            runs.append(run)
            continue
        jobrun.data_put(connection, run.id, {"failure_class": "infra"})
        jobrun.event(connection, run.id, "job.poisoned", actor, {"reason": reason})
        finished = state_runs.finish(connection, run.id, holder, "failed", error=reason)
        if finished is not None:
            ended.append(finished)
    gates.claimed(runs)
    return Passed(runs, ended, claimed.ticks, claimed.full)
