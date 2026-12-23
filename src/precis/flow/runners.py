"""Release runners. Only the execution hook can launch external work."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, ClassVar, Protocol, TypeGuard

from precis.flow.template import BLOCK

Json = dict[str, Any]


@dataclass(frozen=True)
class Outcome:
    key: str
    summary: str
    receipt: Json = field(default_factory=dict)


def blocked(why: str) -> Outcome:
    return Outcome(BLOCK, why)


@dataclass(frozen=True)
class Inputs:
    skill: str
    prev: Json
    options: Json
    exclude_vendors: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Facts:
    answer: Json
    # Only the runner writes the receipt and model fields.
    observed: Json = field(default_factory=dict)


class Execution(Protocol):
    def compute(self, inputs: Inputs) -> Facts: ...
    def session(self, inputs: Inputs, *, writable: bool, review: bool) -> Facts: ...


def strings(value: Any) -> TypeGuard[list[str]]:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(s, str) and s.strip() for s in value)
    )


class StepRunner:
    job_type: ClassVar[str]
    executor = "job_inproc"
    OUTCOMES = frozenset({"OK", BLOCK})

    @classmethod
    def pre(cls, inputs: Inputs) -> Inputs | Outcome:
        return inputs

    @classmethod
    def run(cls, inputs: Inputs, io: Execution) -> Facts:
        raise NotImplementedError

    @classmethod
    def post(cls, inputs: Inputs, facts: Facts) -> Outcome:
        key = facts.answer.get("outcome")
        summary = facts.answer.get("summary")
        if not isinstance(key, str) or key not in cls.OUTCOMES:
            return blocked("The reply has no recognized outcome.")
        if not isinstance(summary, str) or not summary.strip():
            return blocked("The reply needs a summary.")
        return Outcome(key, summary.strip().splitlines()[0][:700], facts.observed)


class ComputeStep(StepRunner):
    job_type = "compute"

    @classmethod
    def run(cls, inputs: Inputs, io: Execution) -> Facts:
        return io.compute(inputs)

    @classmethod
    def post(cls, inputs: Inputs, facts: Facts) -> Outcome:
        result = super().post(inputs, facts)
        if result.key == BLOCK:
            return result
        if not isinstance(facts.observed.get("params_used"), dict):
            return blocked("Missing resolved calculation parameters.")
        return replace(
            result,
            receipt={**facts.observed, "vendor_class": inputs.prev.get("vendor_class")},
        )


class LlmStep(StepRunner):
    writable = False
    review = False

    @classmethod
    def run(cls, inputs: Inputs, io: Execution) -> Facts:
        return io.session(inputs, writable=cls.writable, review=cls.review)

    @classmethod
    def post(cls, inputs: Inputs, facts: Facts) -> Outcome:
        result = super().post(inputs, facts)
        if result.key != BLOCK:
            vendor = facts.observed.get("vendor_class")
            if not vendor or vendor in inputs.exclude_vendors:
                return blocked("The vendor does not meet the independence requirement.")
        return result


class LlmReadOnlyStep(LlmStep):
    job_type = "llm_ro"

    @classmethod
    def post(cls, inputs: Inputs, facts: Facts) -> Outcome:
        result = super().post(inputs, facts)
        if result.key == BLOCK:
            return result
        answer = facts.answer
        if (
            result.key == "OK"
            and inputs.skill == "garden-review"
            and answer.get("decision") not in ("apply", "discard")
        ):
            return blocked(
                "The review must explicitly approve or discard the proposed actions."
            )
        if (
            result.key == "OK"
            and inputs.skill == "garden-propose"
            and not isinstance(answer.get("actions"), list)
        ):
            return blocked("The proposal must be a list of actions.")
        if inputs.skill == "gripe-triage" and result.key == "OK":
            if not answer.get("code_anchor") or not str(
                answer.get("target_plan", "")
            ).startswith("td"):
                return blocked("Triage needs a verified code anchor and a plan.")
        payload: Json = {
            k: answer[k]
            for k in (
                "items",
                "quote",
                "source",
                "chain",
                "params",
                "findings",
                "code_anchor",
                "target_plan",
                "actions",
                "decision",
            )
            if k in answer
        }
        return replace(result, receipt={**payload, **result.receipt})


class LlmCodeStep(LlmStep):
    job_type = "llm_code"
    writable = True

    @classmethod
    def post(cls, inputs: Inputs, facts: Facts) -> Outcome:
        result = super().post(inputs, facts)
        if result.key == BLOCK:
            return result
        answer, obs = facts.answer, facts.observed
        files = obs.get("files_changed")
        if (
            not strings(files)
            or not strings(answer.get("files_changed"))
            or sorted(files) != sorted(answer["files_changed"])
        ):
            return blocked("File list is empty or disagrees with the checkout.")
        if not obs.get("sha") or obs.get("ruff_rc") != 0:
            return blocked("Missing checked commit or failed lint.")
        if inputs.skill == "role-test-author":
            cmd = answer.get("test_cmd")
            if (
                not isinstance(cmd, str)
                or not cmd.strip()
                or any(not f.startswith("tests/") for f in files)
                or obs.get("test_rc") != 1
                or not obs.get("red_baseline_verified")
            ):
                return blocked("Missing test command or independent red baseline.")
        elif (
            not strings(answer.get("gate_cmds"))
            or obs.get("test_rc") != 0
            or not obs.get("paths")
        ):
            return blocked("The implementation needs scoped passing tests and lint.")
        return result


class CodeReviewStep(LlmReadOnlyStep):
    OUTCOMES = frozenset({"LAND", "FIX", BLOCK})
    review = True

    @classmethod
    def pre(cls, inputs: Inputs) -> Inputs | Outcome:
        producer = inputs.prev.get("vendor_class") or inputs.options.get(
            "producer_vendor"
        )
        if not inputs.prev.get("sha"):
            return blocked("Review needs a candidate commit.")
        return replace(
            inputs, exclude_vendors=frozenset({producer}) if producer else frozenset()
        )

    @classmethod
    def post(cls, inputs: Inputs, facts: Facts) -> Outcome:
        result = super().post(inputs, facts)
        if result.key == BLOCK:
            return result
        if result.key == "FIX" and not strings(facts.answer.get("findings")):
            return blocked("FIX needs specific findings.")
        if result.key == "LAND" and (
            facts.observed.get("test_rc") != 0
            or facts.observed.get("ruff_rc") != 0
            or not facts.observed.get("files_changed")
        ):
            return blocked("Review needs an independently checked change.")
        # A FIX resumes at the rejected commit, including the original test paths.
        return replace(result, receipt={**inputs.prev, **result.receipt})


class LlmVerifyStep(LlmReadOnlyStep):
    OUTCOMES = frozenset({"OK", "RETRY", BLOCK})

    @classmethod
    def pre(cls, inputs: Inputs) -> Inputs | Outcome:
        producer = inputs.prev.get("vendor_class")
        if not producer:
            return blocked("Missing evidence producer.")
        items = inputs.prev.get("items")
        if items is None and inputs.prev.get("quote"):
            items = [{k: inputs.prev.get(k) for k in ("quote", "source", "chain")}]
        if inputs.skill == "garden-review":
            items = inputs.prev.get("actions")
        if (
            not isinstance(items, list)
            or (not items and inputs.skill != "garden-review")
            or not all(isinstance(i, dict) and i for i in items)
        ):
            return blocked("No evidence to verify.")
        return replace(
            inputs,
            prev={**inputs.prev, "items": items},
            exclude_vendors=frozenset({producer}),
        )
