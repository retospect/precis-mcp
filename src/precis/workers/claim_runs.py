"""Claim job.run work using explicit caller policy in one borrowed transaction.

Read windows without locks, then lock each pick so peers can rank the same window.
Take stamps state, lease, holder and start time together; no later stamp is needed.
Dead claims follow core.lease_dead inside candidates and take.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from precis import jobrun
from precis.jobrun import Holder, Run, Where
from precis.workers.claim_order import Policy, Ranking

log = logging.getLogger(__name__)
_ORIGINS = ("human", "agent", "recurring", "background")


@dataclass(frozen=True)
class Limits:
    """Host running caps and the executor slots kept for individual job types."""

    per_type: Mapping[str, int]
    executor: int | None
    reserve: Mapping[str, int]


@dataclass(frozen=True)
class Admission:
    """Reservation to retain and optional top-level run data patch."""

    reserved: Any = None
    data: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Claimed:
    """Taken runs, updated background-share counter and full origin reads."""

    runs: list[Run]
    ticks: int
    full: tuple[str, ...]


def claim_runs(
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
    policy: Policy,
    usage: Mapping[str, float],
    ticks: int,
    limits: Limits,
    types: Collection[str],
    window: int = 250,
    reclaim: bool = True,
    reclaim_counts: bool = False,
    paused: Callable[[Sequence[Run]], Collection[int]],
    admit: Callable[[Run, bool], Admission | None],
    refund: Callable[[Run, Any], None],
    serialize: Callable[[str], bool],
) -> Claimed:
    """Reclaim dead leases, then rank and take waiting runs without committing.

    Callbacks borrow the same transaction. A reservation left by an earlier
    claim is cleared and refunded before admission, and stays refunded when
    admission refuses the run; with reclaim off a waiting run keeps its own.
    Returned runs are exactly the snapshots from take, before any data patch.
    """
    if limit <= 0:
        raise ValueError("Pass a positive claim limit")
    if not types:
        return Claimed([], ticks, ())
    allowed_types = sorted(set(types))
    reclaimed: list[Run] = []

    def take(run: Run, admission: Admission) -> Run | None:
        taken = jobrun.take(
            connection, run.id, holder, lease, reserved=admission.reserved, code=code
        )
        if taken is not None and admission.data is not None:
            jobrun.data_put(connection, taken.id, dict(admission.data))
        return taken

    if reclaim:
        dead = [
            run
            for run in jobrun.candidates(
                connection,
                executor,
                target,  # type: ignore[arg-type]  # SQL NULL permits only unpinned runs.
                min(2, limit),
                only_types=allowed_types,
                reclaim=True,
            )
            if run.state == "running"
        ]
        held = set(paused(dead)) if dead else set()
        for run in dead:
            if run.id in held:
                continue
            if run.reserved is not None:
                value = jobrun.unreserve(connection, run.id)
                refund(run, value)
                run = replace(run, reserved=None)
            admission = admit(run, True)
            if admission is not None:
                taken = take(run, admission)
                if taken is not None:
                    reclaimed.append(taken)

    fresh = limit - len(reclaimed) if reclaim_counts else limit
    if fresh <= 0:
        return Claimed(reclaimed, ticks, ())

    def counts() -> dict[str, int]:
        return {
            row.key[0]: row.n
            for row in jobrun.count(
                connection,
                Where(executor=executor, states=("running",), holder_host=host),
                by=("job_type",),
            )
        }

    running = counts()
    if limits.executor is not None:
        if sum(running.values()) >= limits.executor:
            return Claimed(reclaimed, ticks, ())
        if not serialize(f"claim-exec-cap:{executor}:{host}"):
            return Claimed(reclaimed, ticks, ())
    closed = {
        name
        for name in sorted(set(limits.per_type) & set(allowed_types))
        if not serialize(f"claim-cap:{name}:{host}")
    }
    running = counts()
    total = sum(running.values())
    if limits.executor is not None and total >= limits.executor:
        return Claimed(reclaimed, ticks, ())
    reserve_total = sum(limits.reserve.values())

    def at_limit(name: str) -> bool:
        n = running.get(name, 0)
        cap = limits.per_type.get(name)
        if name in closed or (cap is not None and n >= cap):
            return True
        if limits.executor is None:
            return False
        if total >= limits.executor:
            return True
        own = limits.reserve.get(name, 0)
        if total >= limits.executor - reserve_total and name not in limits.reserve:
            return True
        return n >= own and total >= limits.executor - (reserve_total - own)

    open_types = [name for name in allowed_types if not at_limit(name)]
    if not open_types:
        return Claimed(reclaimed, ticks, ())

    candidates: list[Run] = []
    read_counts: dict[str, int] = {}
    full: list[str] = []
    for origin in _ORIGINS:
        rows = jobrun.runs(
            connection,
            Where(
                executor=executor,
                states=("queued", "yielded"),
                origin=origin,
                job_type=open_types,
                for_host=target,
                time="due_at",
                until=now,
            ),
            order="queue",
            limit=window,
        )
        read_counts[origin] = len(rows)
        if len(rows) == window:
            full.append(origin)
        candidates.extend(
            rows if target is not None else [r for r in rows if r.target_host is None]
        )
    oldest = jobrun.runs(
        connection,
        Where(
            executor=executor,
            states=("queued", "yielded"),
            origin="background",
            job_type=open_types,
            for_host=target,
            time="due_at",
            until=now,
        ),
        order="oldest",
        limit=1,
    )
    seen = {run.id for run in candidates}
    candidates.extend(
        run
        for run in oldest
        if run.id not in seen and (target is not None or run.target_host is None)
    )
    held = set(paused(candidates)) if candidates else set()
    for origin in _ORIGINS:
        n_paused = sum(run.origin == origin and run.id in held for run in candidates)
        if origin in full or n_paused:
            log.info(
                "claim window executor=%s class=%s rows=%d full=%s paused=%d",
                executor,
                origin,
                read_counts[origin],
                origin in full,
                n_paused,
            )
    candidates = [run for run in candidates if run.id not in held]
    ranking = Ranking(candidates, now=now, policy=policy, usage=usage, ticks=ticks)
    claimed: list[Run] = []
    locked_count = 0
    while len(claimed) < fresh and locked_count < 3 * fresh:
        picked = ranking.next()
        if picked is None:
            break
        run = picked
        if at_limit(run.job_type):
            continue
        locked = jobrun.lock(
            connection,
            [run.id],
            executor,
            target,  # type: ignore[arg-type]  # SQL NULL permits only unpinned runs.
            1,
            reclaim=False,
        )
        if not locked:
            continue
        locked_count += 1
        run = locked[0]
        if reclaim and run.reserved is not None:
            # A waiting run can still carry the reservation of an earlier claim.
            refund(run, jobrun.unreserve(connection, run.id))
            run = replace(run, reserved=None)
        admission = admit(run, False)
        if admission is None:
            continue
        taken = take(run, admission)
        if taken is None:
            continue
        claimed.append(taken)
        ranking.claimed(taken)
        running[taken.job_type] = running.get(taken.job_type, 0) + 1
        total += 1
    return Claimed(reclaimed + claimed, ranking.ticks, tuple(full))
