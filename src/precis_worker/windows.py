"""Read the bounded queue after serializing a host's admission limits.

All operations borrow the pass connection. Re-read counts under the
transaction locks. Let a restarted launch earn a place against the same
host census as queued work. No admission decision is made on a snapshot.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from psycopg import Connection

import precis_jobrun as jobs

__all__ = [
    "OCCUPIED",
    "ORIGINS",
    "Candidates",
    "Capacity",
    "Census",
    "Limits",
    "Scope",
    "read",
]

ORIGINS = ("human", "agent", "recurring", "background")
# A cancellation request signals a stop. Only the terminal transition
# establishes that an invocation or child has actually stopped.
OCCUPIED = ("running", "cancel_requested")


@dataclass(frozen=True)
class Limits:
    """Host running caps and the executor slots kept for individual job types."""

    per_type: Mapping[str, int]
    executor: int | None
    reserve: Mapping[str, int]

    def full(self, name: str, running: Mapping[str, int], total: int) -> bool:
        """Check type, whole executor and reserved capacity against one census."""
        n = running.get(name, 0)
        cap = self.per_type.get(name)
        if cap is not None and n >= cap:
            return True
        if self.executor is None:
            return False
        own = self.reserve.get(name, 0)
        shared = self.executor - sum(self.reserve.values())
        return total >= self.executor or (n >= own and total >= shared + own)


@dataclass(frozen=True, slots=True, kw_only=True)
class Scope:
    """One lane's offers and the inactive or damaged entries already observed."""

    executor: str
    host: str
    target: str | None
    types: tuple[str, ...]
    unavailable: Sequence[int] = ()
    restarts: Sequence[int] = ()
    unreadable: Sequence[int] = ()
    paused_dead: Sequence[int] = ()

    def dead(self, connection: Connection[Any], limit: int) -> list[jobs.Run]:
        """Lock candidates with outstanding effects and damaged debits filtered first."""
        request = jobs.Restart(
            executor=self.executor,
            host=self.target,
            only_types=self.types,
            skip_inactive=self.unavailable,
            exclude_ids=(*self.unreadable, *self.paused_dead),
        )
        return jobs.reclaimable(connection, min(2, limit), request)

    def waiting(self, names: Sequence[str], now: datetime) -> jobs.Window:
        """Use one eligibility predicate for the ranked and oldest reads."""
        return jobs.Window(
            executor=self.executor,
            states=("queued", "yielded"),
            job_type=names,
            skip_inactive=self.unavailable,
            exclude_ids=self.unreadable,
            for_host=self.target,
            unpinned_only=self.target is None,
            time="due_at",
            until=now,
        )


@dataclass(slots=True)
class Census:
    """Update caps and reserved shares only after individual takes succeed."""

    limits: Limits
    closed: set[str]
    running: dict[str, int]
    total: int

    def full(self, name: str) -> bool:
        """Check the closed types and current pass occupancy before a pick."""
        return name in self.closed or self.limits.full(name, self.running, self.total)

    def claimed(self, name: str) -> None:
        """Charge one new take to the type and executor for this pass."""
        self.running[name] = self.running.get(name, 0) + 1
        self.total += 1


@dataclass(frozen=True, slots=True)
class Capacity:
    """Check caps after the appropriate non-waiting transaction locks."""

    connection: Connection[Any]
    scope: Scope
    limits: Limits
    serialize: Callable[[str], bool]

    def _counts(self, extra: Sequence[int] = ()) -> dict[str, int]:
        scope = self.scope
        where = jobs.Where(
            executor=scope.executor,
            states=OCCUPIED,
            holder_host=scope.host,
            skip_inactive=(*scope.unavailable, *scope.restarts, *extra),
        )
        return {
            row.key[0]: row.n
            for row in jobs.count(self.connection, where, by=("job_type",))
        }

    def _executor(self) -> bool:
        return self.serialize(f"claim-exec-cap:{self.scope.executor}:{self.scope.host}")

    def _type(self, name: str) -> bool:
        return self.serialize(f"claim-cap:{name}:{self.scope.host}")

    def at_restart_limit(self, run: jobs.Run) -> bool:
        """Exclude only the row that is still idle under its lock."""
        name = run.job_type
        limits = self.limits
        if limits.executor is None and name not in limits.per_type:
            return False
        if limits.executor is not None and not self._executor():
            return True
        if name in limits.per_type and not self._type(name):
            return True
        active = self._counts((run.id,))
        return limits.full(name, active, sum(active.values()))

    def fresh(self) -> Census | None:
        """Check total capacity before and after the executor and type locks."""
        running = self._counts()
        cap = self.limits.executor
        if cap is not None and (sum(running.values()) >= cap or not self._executor()):
            return None
        capped = sorted(set(self.limits.per_type).intersection(self.scope.types))
        closed = {name for name in capped if not self._type(name)}
        running = self._counts()
        total = sum(running.values())
        if cap is not None and total >= cap:
            return None
        return Census(self.limits, closed, running, total)


@dataclass(frozen=True, slots=True)
class Candidates:
    """One queue window per origin, plus the oldest background job once."""

    rows: list[jobs.Run]
    counts: dict[str, int]
    full: tuple[str, ...]


def read(connection: Connection[Any], where: jobs.Window, size: int) -> Candidates:
    """Bound each origin separately before applying cross-class fairness."""
    counts: dict[str, int] = {}
    candidates: list[jobs.Run] = []
    for origin in ORIGINS:
        rows = jobs.runs(
            connection, replace(where, origin=origin), order="queue", limit=size
        )
        counts[origin] = len(rows)
        candidates.extend(rows)
    oldest = jobs.runs(
        connection, replace(where, origin="background"), order="oldest", limit=1
    )
    seen = {run.id for run in candidates}
    candidates.extend(run for run in oldest if run.id not in seen)
    full = tuple(origin for origin, count in counts.items() if count == size)
    return Candidates(candidates, counts, full)
