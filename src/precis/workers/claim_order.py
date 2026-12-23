"""Application policy adapter for the native claim order."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from precis.jobapi import Run
from precis.utils.dispatch_score import (
    CLAIM_BAND_META_KEY,
    FINISH_FIRST_SCORE,
    RELEASE_CLAIM_BAND,
)
from precis_worker import order
from precis_worker.order import lane

__all__ = ["Policy", "Ranking", "lane"]


@dataclass(frozen=True)
class Policy:
    """All external inputs to a claim pass, including resolved job metadata."""

    class_rank: bool
    age_step_s: float
    class_age_s: float
    factory_types: frozenset[str]
    release_types: frozenset[str]
    lane_weights: Mapping[str, float]
    eligible_lanes: frozenset[str]
    host_count: Mapping[str, int]
    warm_model: Mapping[str, str]
    default_host: str
    background_every: int
    charge_s: float
    requires: Callable[[Run], Mapping[str, int]]
    model: Callable[[Run], str | None]

    def _release(self, run: Run) -> bool:
        return (
            run.job_type in self.release_types
            or (run.data or {}).get(CLAIM_BAND_META_KEY) == RELEASE_CLAIM_BAND
        )

    @staticmethod
    def _unscored(run: Run) -> float:
        return FINISH_FIRST_SCORE if run.job_type == "land_slice" else 0.0

    def resolved(self) -> order.Policy:
        """Supply application-specific bands and scoring to the shared ranker."""
        return order.Policy(
            class_rank=self.class_rank,
            age_step_s=self.age_step_s,
            class_age_s=self.class_age_s,
            preferred=self.factory_types,
            release=self._release,
            unscored=self._unscored,
            lane_weights=self.lane_weights,
            eligible_lanes=self.eligible_lanes,
            host_count=self.host_count,
            warm_model=self.warm_model,
            default_host=self.default_host,
            background_every=self.background_every,
            charge_s=self.charge_s,
            requires=self.requires,
            model=self.model,
        )


class Ranking(order.Ranking):
    """Preserve the application constructor and resolve its vocabulary once."""

    def __init__(
        self,
        runs: Sequence[Run],
        *,
        now: datetime,
        policy: Policy,
        usage: Mapping[str, float],
        ticks: int,
    ) -> None:
        super().__init__(
            runs, now=now, policy=policy.resolved(), usage=usage, ticks=ticks
        )
