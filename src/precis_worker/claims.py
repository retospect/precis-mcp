"""Take a bounded pass of queued or abandoned work under one transaction.

The caller supplies immutable lane settings and live admission, pause,
recovery and refund operations on this connection. The caller must commit
before dispatch and roll back every exception. Neither provider work nor
transaction ownership belongs to the scheduler.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from psycopg import Connection

import precis_jobrun as jobs
from precis_jobrun import Holder, Run

from . import budget, grants, holds, order, windows

__all__ = ["Admission", "Claimed", "Hooks", "Request", "claim_runs"]


@dataclass(frozen=True)
class Admission:
    """Reservation to retain and optional top-level run data patch."""

    reserved: Any = None
    data: Mapping[str, Any] | None = None
    renewable: bool = False


@dataclass(frozen=True)
class Claimed:
    """Taken runs, updated background-share counter and full origin reads."""

    runs: list[Run]
    ticks: int
    full: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Request:
    """Inputs held constant while a single executor polls its lane."""

    scope: windows.Scope
    holder: Holder
    lease: timedelta
    code: str | None
    limit: int
    now: datetime
    policy: order.Policy
    usage: Mapping[str, float]
    ticks: int
    limits: windows.Limits
    window: int = 250
    reclaim: bool = True
    reclaim_counts: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Hooks:
    """Operations on the caller's connection. Never commit from a hook."""

    paused: Callable[[Sequence[Run]], Collection[int]]
    recheck: Callable[[Sequence[Run]], Collection[int]]
    admit: Callable[[Run, bool], Admission | None]
    refund: Callable[[Run, Any], None]
    serialize: Callable[[str], bool]
    restart: Callable[[Run], bool]
    detached: Callable[[Run], str | None]
    ready: Callable[[Run], bool] | None = None
    report: Callable[[str, str, int, bool, int], None] | None = None
    reconsider: Callable[[], Collection[int]] | None = None


@dataclass(slots=True)
class _Pass:
    connection: Connection[Any]
    request: Request
    hooks: Hooks
    capacity: windows.Capacity
    returned: bool = False

    def _lock(self, ids: list[int], limit: int) -> list[Run]:
        scope = self.request.scope
        selection = jobs.Selection(
            executor=scope.executor, host=scope.target, reclaim=False
        )
        return jobs.lock(self.connection, ids, limit, selection)

    def _deferred(self, run: Run) -> bool:
        """Only reclaimers may settle an earlier debit without a pending effect."""
        return run.reserved is not None and (
            not self.request.reclaim
            or run.launch_outstanding
            or self.hooks.detached(run) is not None
            or not holds.readable(run)
        )

    def _clear(self, run: Run) -> Run | None:
        if run.reserved is None:
            return run
        if self.hooks.ready is not None and not self.hooks.ready(run):
            return None
        self.hooks.refund(run, jobs.unreserve(self.connection, run.id))
        self.returned = True
        return replace(run, reserved=None)

    def _take(self, run: Run, reclaimed: bool) -> Run | None:
        admission = self.hooks.admit(run, reclaimed)
        if admission is None:
            return None
        conn = self.connection
        request = self.request
        reserved = admission.reserved
        if admission.renewable:
            reserved = holds.attach(
                conn, run.id, reserved, request.holder, request.lease
            )
        lease = jobs.InitialLease(
            holder=request.holder,
            lease=request.lease,
            reserved=reserved,
            code=request.code,
        )
        take = grants.take_renewable if admission.renewable else jobs.take
        taken = take(conn, run.id, lease)
        if taken is None:
            if reserved is not None:
                self.hooks.refund(run, reserved)
            return None
        if admission.data is not None:
            jobs.data_put(conn, taken.id, dict(admission.data))
        return taken

    def _restart(self, run: Run) -> Run | None:
        if self.hooks.detached(run):
            # An observer continues an existing operation on its original host.
            holder = self.request.holder
            if run.claimed_by is None or run.claimed_by.host != holder.host:
                return None
            return grants.takeover(self.connection, run, holder, self.request.lease)
        if (
            run.launch_outstanding
            and isinstance(run.reserved, Mapping)
            and "hold_ids" in run.reserved
        ):
            return None
        idle = self._clear(run)
        if idle is None:
            return None
        if self.hooks.restart(idle) and self.capacity.at_restart_limit(idle):
            return None
        return self._take(idle, True)

    def abandoned(self) -> list[Run]:
        """Keep a refused restart's earlier effects and their accounting separate."""
        if not self.request.reclaim:
            return []
        rows = self.request.scope.dead(self.connection, self.request.limit)
        blocked = set(self.hooks.recheck(rows)) if rows else set()
        claimed = []
        for run in rows:
            if run.id in blocked or not holds.verified(self.connection, run):
                continue
            taken = self._restart(run)
            if taken is not None:
                claimed.append(taken)
        return claimed

    def _waiting(self, rows: Sequence[Run]) -> tuple[list[Run], list[int]]:
        """Reject malformed input before ranking. Never strand a refundable debit."""
        rankable = []
        rejected = []
        for run in rows:
            if self._deferred(run):
                continue
            if budget.valid_inputs(run):
                rankable.append(run)
            elif self.request.reclaim and run.reserved is not None:
                rejected.append(run)
        blocked = set(self.hooks.paused(rejected)) if rejected else set()
        return rankable, [r.id for r in rejected if r.id not in blocked]

    def _recover(self, ids: list[int], names: Sequence[str], limit: int) -> None:
        """Use a separate bounded lock window to return abandoned invalid requests."""
        if not ids:
            return
        rows = self._lock(ids, limit)
        blocked = set(self.hooks.recheck(rows)) if rows else set()
        for run in rows:
            if run.id in blocked or run.job_type not in names:
                continue
            if run.reserved is None or self._deferred(run):
                continue
            if holds.verified(self.connection, run) and not budget.valid_inputs(run):
                self._clear(run)

    def _window(
        self, names: Sequence[str], limit: int
    ) -> tuple[windows.Candidates, list[Run]]:
        """Refresh a bounded read once when a real refund admits a waiting peer."""
        request = self.request
        where = request.scope.waiting(names, request.now)
        batch = windows.read(self.connection, where, request.window)
        candidates, rejected = self._waiting(batch.rows)
        self._recover(rejected, names, limit)
        if self.returned and self.hooks.reconsider is not None:
            eligible = set(self.hooks.reconsider())
            if eligible:
                skip = tuple(n for n in where.skip_inactive if n not in eligible)
                refreshed = replace(where, skip_inactive=skip)
                batch = windows.read(self.connection, refreshed, request.window)
                # The recovery budget is already spent. New invalid rows wait.
                candidates, _ = self._waiting(batch.rows)
        return batch, candidates

    def _eligible(
        self, batch: windows.Candidates, candidates: Sequence[Run]
    ) -> list[Run]:
        held = set(self.hooks.paused(candidates)) if candidates else set()
        if self.hooks.report is not None:
            for origin, n in batch.counts.items():
                paused = sum(
                    run.origin == origin and run.id in held for run in candidates
                )
                full = origin in batch.full
                if full or paused:
                    self.hooks.report(
                        self.request.scope.executor, origin, n, full, paused
                    )
        return [r for r in candidates if r.id not in held]

    def _selected(self, run: Run, name: str) -> Run | None:
        if (
            run.job_type != name
            or self._deferred(run)
            or not holds.verified(self.connection, run)
            or run.id in self.hooks.recheck([run])
        ):
            return None
        idle = self._clear(run)
        return None if idle is None else self._take(idle, False)

    def _ranked(
        self, ranking: order.Ranking, census: windows.Census, limit: int
    ) -> list[Run]:
        claimed: list[Run] = []
        locked_count = 0
        while len(claimed) < limit and locked_count < 3 * limit:
            picked = ranking.next()
            if picked is None:
                break
            if census.full(picked.job_type):
                continue
            locked = self._lock([picked.id], 1)
            if not locked:
                continue
            locked_count += 1
            taken = self._selected(locked[0], picked.job_type)
            if taken is not None:
                claimed.append(taken)
                ranking.claimed(taken)
                census.claimed(taken.job_type)
        return claimed

    def fresh(self, prior: list[Run], limit: int) -> Claimed:
        request = self.request
        census = self.capacity.fresh()
        if census is None:
            return Claimed(prior, request.ticks, ())
        names = [name for name in request.scope.types if not census.full(name)]
        if not names:
            return Claimed(prior, request.ticks, ())
        batch, ready = self._window(names, 3 * limit)
        candidates = self._eligible(batch, ready)
        ranking = order.Ranking(
            candidates,
            now=request.now,
            policy=request.policy,
            usage=request.usage,
            ticks=request.ticks,
        )
        taken = self._ranked(ranking, census, limit)
        return Claimed(prior + taken, ranking.ticks, batch.full)


def claim_runs(connection: Connection[Any], request: Request, hooks: Hooks) -> Claimed:
    """Return original take snapshots. The transaction is still open."""
    if request.limit <= 0:
        raise ValueError("Pass a positive claim limit")
    if not request.scope.types:
        return Claimed([], request.ticks, ())
    capacity = windows.Capacity(
        connection, request.scope, request.limits, hooks.serialize
    )
    poll = _Pass(connection, request, hooks, capacity)
    prior = poll.abandoned()
    limit = request.limit - len(prior) if request.reclaim_counts else request.limit
    if limit <= 0:
        return Claimed(prior, request.ticks, ())
    return poll.fresh(prior, limit)
