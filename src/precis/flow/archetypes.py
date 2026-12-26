"""Immutable post-pilot templates. Each transition is checked at import."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from importlib.resources import files
from types import MappingProxyType

from precis_load.availability import WORK_CLASSES
from precis_load.overlay import OFFERING_GROUPS

from precis.flow.runners import (
    CodeReviewStep,
    ComputeStep,
    LlmCodeStep,
    LlmReadOnlyStep,
    LlmVerifyStep,
    StepRunner,
)
from precis.flow.template import END_BLOCKED as B
from precis.flow.template import END_DONE as D


class Triage(LlmReadOnlyStep):
    OUTCOMES = frozenset({"OK", "NOISE", "BLOCK"})


class Analysis(LlmReadOnlyStep):
    OUTCOMES = frozenset({"OK", "RETRY", "BLOCK"})


class ChainCheck(ComputeStep):
    OUTCOMES = frozenset({"INVALID", "MORE", "READY", "BLOCK"})


def role(skill: str) -> str:
    return (
        files("precis.flow.roles").joinpath(skill + ".md").read_text(encoding="utf-8")
    )


@dataclass(frozen=True)
class Step:
    label: int
    runner_cls: type[StepRunner]
    skill_or_fn: str
    next: Mapping[str, int | str]
    tier_ladder: tuple[str, ...] = ("exec", "plan")
    retry_tier_ladder: tuple[str, ...] = ()
    work_class: str = "deliverable"
    timeout_s: int = 900
    max_visits: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "next", MappingProxyType(dict(self.next)))
        if set(self.next) != self.runner_cls.OUTCOMES or self.next.get("BLOCK") != B:
            raise ValueError(f"{self.label} needs exact outcomes and a terminal BLOCK")
        if not self.tier_ladder or any(
            t not in OFFERING_GROUPS for t in self.tier_ladder + self.retry_tier_ladder
        ):
            raise ValueError("Invalid offering group")
        if (
            self.work_class not in WORK_CLASSES
            or type(self.max_visits) is not int
            or self.max_visits < 1
            or type(self.timeout_s) is not int
            or self.timeout_s < 1
        ):
            raise ValueError("Invalid work class, visit limit or timeout")

    def ladder(self, visit: int) -> tuple[str, ...]:
        return (
            self.retry_tier_ladder
            if visit >= 2 and self.retry_tier_ladder
            else self.tier_ladder
        )


def flow(*steps: Step) -> Mapping[int, Step]:
    by_id = {s.label: s for s in steps}
    if len(steps) != len(by_id) or 100 not in by_id:
        raise ValueError("Expected distinct labels and an entry at 100")
    for step in steps:
        if any(t not in by_id and t not in (B, D) for t in step.next.values()):
            raise ValueError("Unknown step target")
    return MappingProxyType(by_id)


def ok(target: int | str) -> dict[str, int | str]:
    return {"OK": target, "BLOCK": B}


_PLAN = ("plan", "exec")
_RETRY = ("exec", "plan")
BUDGET = 20
TEMPLATES = MappingProxyType(
    {
        "coding": flow(
            Step(100, Triage, "gripe-triage", {"OK": 200, "NOISE": D, "BLOCK": B}),
            Step(200, LlmCodeStep, "role-test-author", ok(300)),
            Step(
                300,
                LlmCodeStep,
                "role-coder",
                ok(400),
                ("code", "exec"),
                _RETRY,
                max_visits=3,
            ),
            Step(
                400,
                CodeReviewStep,
                "code-review",
                {"LAND": D, "FIX": 300, "BLOCK": B},
                _PLAN,
                max_visits=3,
            ),
        ),
        "code_review": flow(
            Step(
                100,
                CodeReviewStep,
                "code-review",
                {"LAND": D, "FIX": B, "BLOCK": B},
                _PLAN,
            )
        ),
        "paper_read": flow(
            Step(100, ComputeStep, "extract", ok(200)),
            Step(200, LlmReadOnlyStep, "read-paper", ok(300), max_visits=2),
            Step(
                300,
                LlmVerifyStep,
                "verify-quotes",
                {"OK": D, "RETRY": 200, "BLOCK": B},
                max_visits=2,
            ),
        ),
        "fact_find": flow(
            Step(100, LlmReadOnlyStep, "claim-chase", ok(150), max_visits=6),
            Step(
                150,
                ChainCheck,
                "verify_quote_and_chain",
                {"READY": 200, "INVALID": 100, "MORE": 100, "BLOCK": B},
                max_visits=6,
            ),
            Step(
                200,
                LlmVerifyStep,
                "verify-claim",
                {"OK": D, "RETRY": 100, "BLOCK": B},
                _PLAN,
                max_visits=2,
            ),
        ),
        "sim": flow(
            Step(100, LlmReadOnlyStep, "sim-setup", ok(200), max_visits=3),
            Step(200, ComputeStep, "sim-run", ok(300), max_visits=3),
            Step(
                300,
                Analysis,
                "sim-analyze",
                {"OK": D, "RETRY": 100, "BLOCK": B},
                max_visits=3,
            ),
        ),
        "memory_garden": flow(
            Step(
                100,
                LlmReadOnlyStep,
                "garden-propose",
                ok(200),
                ("exec", "code"),
                work_class="background",
                max_visits=2,
            ),
            Step(
                200,
                LlmVerifyStep,
                "garden-review",
                {"OK": 300, "RETRY": 100, "BLOCK": B},
                _PLAN,
                work_class="background",
                max_visits=2,
            ),
            Step(300, ComputeStep, "garden-apply", ok(D), work_class="background"),
        ),
        "triage": flow(
            Step(
                100,
                Triage,
                "gripe-triage",
                {"OK": D, "NOISE": D, "BLOCK": B},
                work_class="background",
            )
        ),
    }
)
