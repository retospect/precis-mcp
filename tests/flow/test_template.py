"""Import-time checks for step templates."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

import pytest

from precis.flow import template
from precis.flow.rules import Attempt, Chain, Done
from precis.flow.template import BLOCK, END_BLOCKED, END_DONE, Step


class _Work:
    """A work runner whose carry changes nothing."""

    OUTCOMES = frozenset({"OK", "BLOCK"})

    @staticmethod
    def carry(chain: Chain, attempt: Attempt, done: Done) -> Chain:
        return chain


class _Review:
    """A review runner whose carry changes nothing."""

    OUTCOMES = frozenset({"LAND", "FIX", "BLOCK"})

    @staticmethod
    def carry(chain: Chain, attempt: Attempt, done: Done) -> Chain:
        return chain


def _step(
    label: str,
    *,
    runner: type[Any] = _Work,
    classes: tuple[str, ...] = ("plan",),
    transitions: Mapping[str, str] | None = None,
    max_visits: int | None = None,
) -> Step:
    """One otherwise-valid work step with the given parts changed."""
    return Step(
        label,
        runner,
        "skill",
        classes,
        dict(transitions)
        if transitions is not None
        else {"OK": END_DONE, BLOCK: END_BLOCKED},
        max_visits=max_visits,
    )


def _coding_steps() -> template.Template:
    """The coding template exactly as specified."""
    return template.template(
        Step(
            "100",
            _Work,
            "plan",
            ("plan",),
            {"OK": "200", BLOCK: END_BLOCKED},
        ),
        Step(
            "200",
            _Work,
            "tests",
            ("exec", "plan"),
            {"OK": "300", BLOCK: END_BLOCKED},
        ),
        Step(
            "300",
            _Work,
            "code",
            ("code", "exec", "plan"),
            {"OK": "500", BLOCK: END_BLOCKED},
        ),
        Step(
            "310",
            _Work,
            "fix",
            ("exec", "plan"),
            {"OK": "500", BLOCK: END_BLOCKED},
        ),
        Step(
            "500",
            _Review,
            "review",
            ("plan",),
            {"LAND": END_DONE, "FIX": "310", BLOCK: END_BLOCKED},
            max_visits=3,
        ),
    )


def test_coding_shape_is_accepted_and_the_template_is_read_only() -> None:
    steps = _coding_steps()
    assert set(steps) == {"100", "200", "300", "310", "500"}
    assert steps["500"].max_visits == 3
    with pytest.raises(TypeError):
        cast(Any, steps)["900"] = _step("900")


def test_a_label_used_twice_is_refused() -> None:
    with pytest.raises(ValueError, match="twice"):
        template.template(_step("100"), _step("100"))


@pytest.mark.parametrize(
    "transitions",
    [
        {"OK": END_DONE},
        {"OK": END_DONE, BLOCK: END_BLOCKED, "EXTRA": END_DONE},
    ],
    ids=["one-outcome-missing", "one-outcome-extra"],
)
def test_next_must_name_exactly_the_runners_outcomes(
    transitions: Mapping[str, str],
) -> None:
    with pytest.raises(ValueError, match="exactly the outcomes"):
        template.template(_step("100", transitions=transitions))


def test_a_target_that_is_no_label_and_no_end_is_refused() -> None:
    transitions = {"OK": "999", BLOCK: END_BLOCKED}
    with pytest.raises(ValueError, match="unknown target"):
        template.template(_step("100", transitions=transitions))


@pytest.mark.parametrize("target", [END_DONE, "200"])
def test_block_leading_anywhere_but_end_blocked_is_refused(target: str) -> None:
    steps = [
        _step("100", transitions={"OK": END_DONE, BLOCK: target}),
    ]
    if target == "200":
        steps.append(_step("200"))
    with pytest.raises(ValueError, match="BLOCK ends blocked"):
        template.template(*steps)


@pytest.mark.parametrize(
    "classes",
    [(), ("not-a-group",)],
    ids=["empty-classes", "unknown-class"],
)
def test_classes_must_be_nonempty_offering_groups(classes: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="offering groups"):
        template.template(_step("100", classes=classes))


@pytest.mark.parametrize("classes", [("plan", "exec"), ("exec", "code")])
def test_classes_not_in_code_exec_plan_order_are_refused(
    classes: tuple[str, ...],
) -> None:
    with pytest.raises(ValueError, match="rise"):
        template.template(_step("100", classes=classes))


def test_a_repeated_class_is_refused() -> None:
    with pytest.raises(ValueError, match="rise"):
        template.template(_step("100", classes=("plan", "plan")))


def test_max_visits_zero_is_refused() -> None:
    with pytest.raises(ValueError, match="positive"):
        template.template(_step("100", max_visits=0))


def _cycle(max_visits: int | None) -> template.Template:
    """A two-step cycle with the bound on one step."""
    return template.template(
        _step("100", transitions={"OK": "200", BLOCK: END_BLOCKED}),
        _step(
            "200",
            transitions={"OK": "100", BLOCK: END_BLOCKED},
            max_visits=max_visits,
        ),
    )


def test_a_cycle_without_any_max_visits_is_refused() -> None:
    with pytest.raises(ValueError, match="cycle"):
        _cycle(None)


def test_a_cycle_with_one_bounded_step_is_accepted() -> None:
    steps = _cycle(1)
    assert set(steps) == {"100", "200"}
    assert steps["200"].max_visits == 1
