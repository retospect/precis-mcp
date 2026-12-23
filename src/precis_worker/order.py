"""Pure claim ordering over runs, with explicit policy and per-pass accounting.

Class promotion and lane weights use the initial candidate set throughout a
pass. Only successful claims change lane usage; attempted picks advance the
background-share counter even when admission subsequently refuses them.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from precis_jobrun import Run

__all__ = ["Policy", "Ranking", "lane"]

_BASE_CLASS = {"human": 0.0, "agent": 1.0, "recurring": 2.0, "background": 3.0}
_RELEASE_CLASS = 2.5


@dataclass(frozen=True, slots=True, kw_only=True)
class Policy:
    """All external inputs to a claim pass, including resolved job metadata."""

    class_rank: bool
    age_step_s: float
    class_age_s: float
    preferred: frozenset[str]
    release: Callable[[Run], bool]
    unscored: Callable[[Run], float]
    lane_weights: Mapping[str, float]
    eligible_lanes: frozenset[str]
    host_count: Mapping[str, int]
    warm_model: Mapping[str, str]
    default_host: str
    background_every: int
    charge_s: float
    requires: Callable[[Run], Mapping[str, int]]
    model: Callable[[Run], str | None]


def lane(run: Run) -> str:
    """Explicit share key, else job type with its non-null pass discriminator."""
    if run.share_key:
        return run.share_key
    params_pass = run.params.get("pass") if isinstance(run.params, dict) else None
    return f"{run.job_type}:{params_pass}" if params_pass is not None else run.job_type


class Ranking:
    """One claim pass; picks consume candidates and claims charge their lanes."""

    def __init__(
        self,
        runs: Sequence[Run],
        *,
        now: datetime,
        policy: Policy,
        usage: Mapping[str, float],
        ticks: int,
    ) -> None:
        self._remaining = list(runs)
        self._now = now
        self._policy = policy
        self._usage = dict(usage)
        self.ticks = ticks
        classes = [self._base(run) for run in runs if run.prio != 1]
        self._top_class = min(classes, default=0.0)
        self._has_release = _RELEASE_CLASS in classes
        lanes = policy.eligible_lanes or {lane(run) for run in runs}
        self._weight_total = sum(policy.lane_weights.get(k, 1.0) for k in lanes) or 1.0

    def _base(self, run: Run) -> float:
        if self._policy.release(run):
            return _RELEASE_CLASS
        return _BASE_CLASS[run.origin]

    def _age(self, run: Run) -> float:
        queued_at = run.queued_at
        if queued_at.tzinfo is None:
            queued_at = queued_at.replace(tzinfo=UTC)
        return max(0.0, (self._now - queued_at).total_seconds())

    def _deficit(self, run: Run) -> float:
        used = sum(self._usage.values())
        key = lane(run)
        fraction = self._usage.get(key, 0.0) / used if used > 0 else 0.0
        return self._policy.lane_weights.get(key, 1.0) / self._weight_total - fraction

    def _affinity(self, run: Run) -> int:
        model = self._policy.model(run)
        host = run.target_host or self._policy.default_host
        return 0 if model and self._policy.warm_model.get(host) == model else 1

    def _urgency(self, run: Run) -> tuple[float, float, float]:
        policy = self._policy
        prio = float(run.prio)
        age = self._age(run)
        age_in_class = age
        if policy.class_rank and prio == 1.0:
            rank, floor = -1.0, 5.0
        elif policy.class_rank:
            base = self._base(run)
            floor_rank = (
                base if self._has_release else min(base, max(self._top_class, 2))
            )
            rank = max(base - int(age // policy.class_age_s), floor_rank)
            floor = 5.0 if rank < 2 else 2.0
            age_in_class -= (base - rank) * policy.class_age_s
        else:
            rank, floor = 0.0, 1.5
        aged = (
            max(prio - age / policy.age_step_s, min(prio, floor))
            if policy.age_step_s > 0
            else prio
        )
        return rank, age_in_class, aged

    def _scarcity(self, run: Run) -> float:
        policy = self._policy
        return max(
            (
                1.0 / count
                for resource in policy.requires(run)
                if (count := policy.host_count.get(resource, 0)) > 0
            ),
            default=0.0,
        )

    def key(
        self, run: Run
    ) -> tuple[float, float, int, int, float, float, float, int, datetime, int]:
        """Current scarcity, fairness, urgency, warmth and FIFO sort key."""
        policy = self._policy
        rank, age_in_class, aged = self._urgency(run)
        scarcity = self._scarcity(run)
        score = run.score
        if score is None:
            score = policy.unscored(run)
        return (
            -scarcity,
            rank,
            int(run.job_type not in policy.preferred) if policy.class_rank else 0,
            -int(run.score is not None and age_in_class > policy.class_age_s),
            -score,
            -self._deficit(run) if policy.class_rank else 0.0,
            aged,
            self._affinity(run),
            run.queued_at,
            run.id,
        )

    def _oldest_background(self) -> Run | None:
        if any(run.prio == 1 or self._base(run) == 0 for run in self._remaining):
            return None
        return min(
            (
                run
                for run in self._remaining
                if self._base(run) == _BASE_CLASS["background"]
            ),
            key=lambda run: (run.queued_at, run.id),
            default=None,
        )

    def next(self) -> Run | None:
        """Remove the next attempted pick, applying the periodic background share."""
        if not self._remaining:
            return None
        run = min(self._remaining, key=self.key)
        if self._policy.class_rank:
            self.ticks += 1
            if self.ticks % self._policy.background_every == 0:
                run = self._oldest_background() or run
        self._remaining.remove(run)
        return run

    def claimed(self, run: Run) -> None:
        """Charge a successful claim so subsequent picks see its lane's service."""
        key = lane(run)
        self._usage[key] = self._usage.get(key, 0.0) + self._policy.charge_s
