"""The coding template: plan, tests, code, review, and a fix after FIX."""

from __future__ import annotations

from precis.flow.steps import (
    CodeReviewStep,
    CodeStep,
    FixStep,
    PlanStep,
    WriteTestsStep,
)
from precis.flow.template import END_BLOCKED, END_DONE, Step, Template, template


def _then(label: str) -> dict[str, str]:
    return {"OK": label, "BLOCK": END_BLOCKED}


CODING: Template = template(
    Step("100", PlanStep, "plan", ("plan",), _then("200")),
    Step("200", WriteTestsStep, "test-author", ("exec", "plan"), _then("300")),
    Step("300", CodeStep, "coder", ("code", "exec", "plan"), _then("500")),
    Step("310", FixStep, "coder", ("exec", "plan"), _then("500")),
    Step(
        "500",
        CodeReviewStep,
        "code-review",
        ("plan",),
        {"LAND": END_DONE, "FIX": "310", "BLOCK": END_BLOCKED},
        max_visits=3,
    ),
)

TEMPLATES: dict[str, Template] = {"coding": CODING}
