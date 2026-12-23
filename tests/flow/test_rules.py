"""Pure chain-rule tests derived from the coding-template specification."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from precis.flow import rules, template
from precis.flow.rules import Attempt, Chain, Done, Failed, VendorError
from precis.flow.template import END_BLOCKED, END_DONE, Step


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


def _carried_to_commit(chain: Chain, done: Done) -> Chain:
    """A carry result that is visibly different from its input."""
    return replace(chain, head=str(done.receipt["commit"]))


class _RecordingWork:
    """A work runner that records carry calls."""

    OUTCOMES = frozenset({"OK", "BLOCK"})
    calls: list[tuple[Chain, Attempt, Done]] = []

    @staticmethod
    def carry(chain: Chain, attempt: Attempt, done: Done) -> Chain:
        _RecordingWork.calls.append((chain, attempt, done))
        return _carried_to_commit(chain, done)


class _RecordingReview:
    """A review runner that records carry calls."""

    OUTCOMES = frozenset({"LAND", "FIX", "BLOCK"})
    calls: list[tuple[Chain, Attempt, Done]] = []

    @staticmethod
    def carry(chain: Chain, attempt: Attempt, done: Done) -> Chain:
        _RecordingReview.calls.append((chain, attempt, done))
        return _carried_to_commit(chain, done)


def _coding_steps(
    work_runner: type[Any] = _Work,
    review_runner: type[Any] = _Review,
) -> template.Template:
    """The coding template exactly as specified."""
    return template.template(
        Step(
            "100",
            work_runner,
            "plan",
            ("plan",),
            {"OK": "200", "BLOCK": END_BLOCKED},
        ),
        Step(
            "200",
            work_runner,
            "tests",
            ("exec", "plan"),
            {"OK": "300", "BLOCK": END_BLOCKED},
        ),
        Step(
            "300",
            work_runner,
            "code",
            ("code", "exec", "plan"),
            {"OK": "500", "BLOCK": END_BLOCKED},
        ),
        Step(
            "310",
            work_runner,
            "fix",
            ("exec", "plan"),
            {"OK": "500", "BLOCK": END_BLOCKED},
        ),
        Step(
            "500",
            review_runner,
            "review",
            ("plan",),
            {"LAND": END_DONE, "FIX": "310", "BLOCK": END_BLOCKED},
            max_visits=3,
        ),
    )


def _two_steps(work_runner: type[Any] = _Work) -> template.Template:
    """Two one-class steps, enough to exercise a move to a next step."""
    return template.template(
        Step(
            "100",
            work_runner,
            "plan",
            ("plan",),
            {"OK": "200", "BLOCK": END_BLOCKED},
        ),
        Step(
            "200",
            work_runner,
            "tests",
            ("plan",),
            {"OK": END_DONE, "BLOCK": END_BLOCKED},
        ),
    )


def _review_steps(
    review_runner: type[Any] = _Review,
    work_runner: type[Any] = _Work,
) -> template.Template:
    """The review/fix cycle, with one-class steps valid on their own."""
    return template.template(
        Step(
            "310",
            work_runner,
            "fix",
            ("plan",),
            {"OK": "500", "BLOCK": END_BLOCKED},
        ),
        Step(
            "500",
            review_runner,
            "review",
            ("plan",),
            {"LAND": END_DONE, "FIX": "310", "BLOCK": END_BLOCKED},
            max_visits=3,
        ),
    )


def _chain(**overrides: Any) -> Chain:
    """A chain with convenient test defaults."""
    chain = Chain(
        td=7,
        flow="coding",
        base="base-sha",
        head="head-sha",
        first_queued_at="2026-01-01T00:00:00Z",
    )
    return replace(chain, **overrides)


def _attempt(group: str, *, offering: str | None = None) -> Attempt:
    return Attempt(
        group=group,
        offering=offering or f"{group}-offering",
        vendor="vendor-a",
        model="model-a",
    )


def _done(outcome: str, *, commit: str | None = "commit-sha") -> Done:
    receipt = {} if commit is None else {"commit": commit}
    return Done(outcome=outcome, summary=f"{outcome} summary", receipt=receipt)


def test_failure_escalates_one_class_at_a_time_and_blocks_after_two_top_tries() -> None:
    steps = _coding_steps()

    first = rules.decide(steps, "300", _chain(), _attempt("code"), Failed("code broke"))
    assert first.kind == "again"
    assert first.label == "300"
    assert first.chain.floor == 1
    assert first.chain.top_tries == 0
    assert first.chain.report == "code broke"

    second = rules.decide(
        steps, "300", first.chain, _attempt("exec"), Failed("exec broke")
    )
    assert second.kind == "again"
    assert second.label == "300"
    assert second.chain.floor == 2
    assert second.chain.top_tries == 0
    assert second.chain.report == "exec broke"

    third = rules.decide(
        steps, "300", second.chain, _attempt("plan"), Failed("plan broke once")
    )
    assert third.kind == "again"
    assert third.label == "300"
    assert third.chain.floor == 2
    assert third.chain.top_tries == 1
    assert third.chain.report == "plan broke once"

    fourth = rules.decide(
        steps, "300", third.chain, _attempt("plan"), Failed("plan broke twice")
    )
    assert fourth.kind == "blocked"
    assert fourth.label == "300"
    assert fourth.question == rules.Q_FAILED
    assert fourth.chain.report == "plan broke twice"


def test_scope_breach_jumps_to_top_without_spending_a_top_attempt() -> None:
    steps = _coding_steps()
    breach = rules.decide(
        steps,
        "300",
        _chain(),
        _attempt("code"),
        Failed("changed a forbidden file", scope_breach=True),
    )
    assert breach.kind == "again"
    assert breach.chain.floor == 2
    assert breach.chain.top_tries == 0

    first_top = rules.decide(
        steps, "300", breach.chain, _attempt("plan"), Failed("top failed once")
    )
    assert first_top.kind == "again"
    assert first_top.chain.top_tries == 1

    second_top = rules.decide(
        steps, "300", first_top.chain, _attempt("plan"), Failed("top failed twice")
    )
    assert second_top.kind == "blocked"
    assert second_top.label == "300"
    assert second_top.question == rules.Q_FAILED


def test_one_class_step_gets_two_attempts_before_blocking() -> None:
    steps = _two_steps()
    first = rules.decide(
        steps, "100", _chain(), _attempt("plan"), Failed("first failure")
    )
    assert first.kind == "again"
    assert first.label == "100"
    assert first.chain.floor == 0
    assert first.chain.top_tries == 1

    second = rules.decide(
        steps, "100", first.chain, _attempt("plan"), Failed("second failure")
    )
    assert second.kind == "blocked"
    assert second.label == "100"
    assert second.question == rules.Q_FAILED


def test_attempt_above_the_floor_still_escalates_from_the_class_that_failed() -> None:
    steps = _coding_steps()
    move = rules.decide(
        steps, "300", _chain(floor=0), _attempt("exec"), Failed("exec failed")
    )
    assert move.kind == "again"
    assert move.label == "300"
    assert move.chain.floor == 2


def test_vendor_error_keeps_the_floor_and_sets_the_offering_aside() -> None:
    steps = _coding_steps()
    retry_at = "2026-01-01T00:10:00Z"
    chain = _chain(floor=1, set_aside={"other-offering": "2026-01-01T00:05:00Z"})
    move = rules.decide(
        steps,
        "300",
        chain,
        _attempt("exec", offering="exec-offering"),
        VendorError("rate limited", retry_at),
    )
    assert move.kind == "again"
    assert move.label == "300"
    assert move.chain.floor == 1
    assert move.chain.set_aside == {
        "other-offering": "2026-01-01T00:05:00Z",
        "exec-offering": retry_at,
    }


def test_three_vendor_errors_in_a_row_block_the_step() -> None:
    steps = _two_steps()
    first = rules.decide(
        steps,
        "100",
        _chain(),
        _attempt("plan"),
        VendorError("crash one", "2026-01-01T00:01:00Z"),
    )
    assert first.kind == "again"
    assert first.chain.vendor_errors == 1

    second = rules.decide(
        steps,
        "100",
        first.chain,
        _attempt("plan"),
        VendorError("crash two", "2026-01-01T00:02:00Z"),
    )
    assert second.kind == "again"
    assert second.chain.vendor_errors == 2

    third = rules.decide(
        steps,
        "100",
        second.chain,
        _attempt("plan"),
        VendorError("crash three", "2026-01-01T00:03:00Z"),
    )
    assert third.kind == "blocked"
    assert third.label == "100"
    assert third.question == rules.Q_VENDOR


def test_a_failed_attempt_restarts_the_vendor_error_count() -> None:
    steps = _two_steps()
    failed = rules.decide(
        steps,
        "100",
        _chain(vendor_errors=2),
        _attempt("plan"),
        Failed("check failed"),
    )
    assert failed.chain.vendor_errors == 0

    after = rules.decide(
        steps,
        "100",
        failed.chain,
        _attempt("plan"),
        VendorError("crash", "2026-01-01T00:03:00Z"),
    )
    assert after.kind == "again"
    assert after.chain.vendor_errors == 1


def test_a_done_attempt_restarts_the_vendor_error_count() -> None:
    steps = _two_steps()
    done_move = rules.decide(
        steps,
        "100",
        _chain(vendor_errors=2),
        _attempt("plan"),
        _done("OK"),
    )
    assert done_move.kind == "next"
    assert done_move.chain.vendor_errors == 0

    after = rules.decide(
        steps,
        "200",
        done_move.chain,
        _attempt("plan"),
        VendorError("crash", "2026-01-01T00:03:00Z"),
    )
    assert after.kind == "again"
    assert after.chain.vendor_errors == 1


def test_session_bound_blocks_the_step_that_would_have_been_queued() -> None:
    steps = _two_steps()
    move = rules.decide(
        steps,
        "100",
        _chain(sessions=rules.MAX_SESSIONS - 1),
        _attempt("plan"),
        _done("OK"),
    )
    assert move.kind == "blocked"
    assert move.label == "200"
    assert move.question == rules.Q_SESSIONS


def test_land_at_the_twentieth_session_is_still_done() -> None:
    steps = _review_steps()
    move = rules.decide(
        steps,
        "500",
        _chain(sessions=rules.MAX_SESSIONS - 1),
        _attempt("plan"),
        _done("LAND"),
    )
    assert move.kind == "done"
    assert move.label is None


def test_review_land_ends_the_chain_done() -> None:
    steps = _review_steps()
    move = rules.decide(steps, "500", _chain(), _attempt("plan"), _done("LAND"))
    assert move.kind == "done"
    assert move.label is None


@pytest.mark.parametrize("prior_visits", [0, 1])
def test_review_fix_at_the_first_and_second_visit_queues_fix(
    prior_visits: int,
) -> None:
    steps = _review_steps()
    chain = _chain(visits={"500": prior_visits})
    move = rules.decide(steps, "500", chain, _attempt("plan"), _done("FIX"))
    assert move.kind == "next"
    assert move.label == "310"
    assert move.chain.visits["500"] == prior_visits + 1


def test_review_fix_at_the_third_visit_blocks_owing_the_fix_step() -> None:
    steps = _review_steps()
    chain = _chain(visits={"500": 2})
    move = rules.decide(steps, "500", chain, _attempt("plan"), _done("FIX"))
    assert move.kind == "blocked"
    assert move.label == "310"
    assert move.question == rules.Q_VISITS
    assert move.chain.visits["500"] == 3


def test_review_block_uses_the_models_question_and_reason() -> None:
    steps = _review_steps()
    done = Done(
        outcome="BLOCK",
        summary="the diff cannot be integrated",
        receipt={},
        question="Which files may the fix change?",
    )
    move = rules.decide(steps, "500", _chain(), _attempt("plan"), done)
    assert move.kind == "blocked"
    assert move.label == "500"
    assert move.reason == "the diff cannot be integrated"
    assert move.question == "Which files may the fix change?"


def test_next_move_starts_fresh_but_keeps_set_aside_receipt_and_visits() -> None:
    steps = _two_steps()
    set_aside = {"bad-offering": "2026-01-01T00:10:00Z"}
    chain = _chain(
        floor=1,
        top_tries=1,
        vendor_errors=2,
        report="old report",
        set_aside=set_aside,
        receipt={"commit": "previous-sha"},
        visits={"100": 2},
    )
    receipt = {"commit": "commit-sha", "ref": "refs/flow/test"}
    move = rules.decide(
        steps,
        "100",
        chain,
        _attempt("plan"),
        Done(outcome="OK", summary="planned", receipt=receipt),
    )
    assert move.kind == "next"
    assert move.label == "200"
    assert move.chain.floor == 0
    assert move.chain.top_tries == 0
    assert move.chain.vendor_errors == 0
    assert move.chain.report is None
    assert move.chain.set_aside == set_aside
    assert move.chain.receipt == receipt
    assert move.chain.visits["100"] == 3


def test_carry_is_called_once_for_ok_and_its_returned_chain_is_carried() -> None:
    _RecordingWork.calls.clear()
    steps = _two_steps(_RecordingWork)
    done = _done("OK", commit="carried-sha")
    move = rules.decide(steps, "100", _chain(), _attempt("plan"), done)
    assert len(_RecordingWork.calls) == 1
    assert _RecordingWork.calls[0][2] is done
    assert move.chain.head == "carried-sha"


@pytest.mark.parametrize("outcome", ["LAND", "FIX"])
def test_carry_is_called_once_for_accepted_review_outcomes(outcome: str) -> None:
    _RecordingReview.calls.clear()
    steps = _review_steps(review_runner=_RecordingReview)
    done = _done(outcome, commit=f"{outcome.lower()}-sha")
    move = rules.decide(steps, "500", _chain(), _attempt("plan"), done)
    assert len(_RecordingReview.calls) == 1
    assert _RecordingReview.calls[0][2] is done
    assert move.chain.head == f"{outcome.lower()}-sha"


def test_carry_is_not_called_for_block_failure_or_vendor_error() -> None:
    steps = _two_steps(_RecordingWork)
    results: tuple[rules.Result, ...] = (
        Done(outcome="BLOCK", summary="blocked", receipt={}, question="What now?"),
        Failed("check failed"),
        VendorError("crash", "2026-01-01T00:10:00Z"),
    )
    for result in results:
        _RecordingWork.calls.clear()
        rules.decide(steps, "100", _chain(), _attempt("plan"), result)
        assert _RecordingWork.calls == []


def test_an_outcome_the_step_does_not_have_raises_value_error() -> None:
    steps = _two_steps()
    with pytest.raises(ValueError, match="no outcome"):
        rules.decide(steps, "100", _chain(), _attempt("plan"), _done("WAT"))


def test_chain_data_round_trip_preserves_every_field() -> None:
    chain = Chain(
        td=9,
        flow="coding",
        base="base-sha",
        head="head-sha",
        plan={"steps": ["one", "two"]},
        tests_commit="tests-sha",
        writer_vendor="vendor-a",
        named={"tests/test_one.py": "changed expectation"},
        findings=("finding one", "finding two"),
        receipt={"commit": "previous-sha"},
        sessions=7,
        visits={"100": 2},
        floor=1,
        top_tries=1,
        vendor_errors=2,
        report="failed report",
        set_aside={"offering-a": "2026-01-01T00:10:00Z"},
        first_queued_at="2026-01-01T00:00:00Z",
        wait_since="2026-01-01T00:01:00Z",
    )
    data = chain.to_data()
    for key in ("prev", "visits", "budget_left", "first_queued_at"):
        assert key in data
    assert data["budget_left"] == rules.MAX_SESSIONS - 7
    assert Chain.from_data(9, "coding", data) == chain


def test_resumed_chain_keeps_carried_facts_and_starts_counts_fresh() -> None:
    chain = Chain(
        td=9,
        flow="coding",
        base="base-sha",
        head="head-sha",
        plan={"steps": ["one"]},
        tests_commit="tests-sha",
        writer_vendor="vendor-a",
        named={"tests/test_one.py": "updated expectation"},
        findings=("finding one",),
        receipt={"commit": "previous-sha"},
        sessions=19,
        visits={"500": 2},
        floor=2,
        top_tries=1,
        vendor_errors=2,
        report="failed report",
        set_aside={"offering-a": "2026-01-01T00:10:00Z"},
        first_queued_at="2026-01-01T00:00:00Z",
    )
    state = chain.state("310")
    now = "2026-01-02T00:00:00Z"
    resumed = Chain.from_state(11, state, now)

    assert resumed.td == 11
    assert resumed.flow == "coding"
    assert resumed.base == "base-sha"
    assert resumed.head == "head-sha"
    assert resumed.plan == {"steps": ["one"]}
    assert resumed.tests_commit == "tests-sha"
    assert resumed.writer_vendor == "vendor-a"
    assert resumed.named == {"tests/test_one.py": "updated expectation"}
    assert resumed.findings == ("finding one",)
    assert resumed.sessions == 0
    assert resumed.visits == {}
    assert resumed.floor == 0
    assert resumed.top_tries == 0
    assert resumed.vendor_errors == 0
    assert resumed.report is None
    assert resumed.set_aside == {}
    assert resumed.first_queued_at == now


def test_blocked_comment_carries_step_reason_question_and_one_state_line() -> None:
    chain = _chain(
        plan={"steps": ["one"]},
        tests_commit="tests-sha",
        writer_vendor="vendor-a",
        findings=("finding one",),
    )
    move = rules.blocked("310", chain, "the bound was reached", rules.Q_VISITS)
    comment = rules.blocked_comment(move)

    assert "Blocked at step 310" in comment
    assert "the bound was reached" in comment
    assert rules.Q_VISITS in comment
    state_lines = [
        line for line in comment.splitlines() if line.startswith(rules.STATE_MARK)
    ]
    assert len(state_lines) == 1
    state = json.loads(state_lines[0][len(rules.STATE_MARK) :])
    assert state["step"] == "310"
    assert state["plan"] == {"steps": ["one"]}
    assert state["base"] == "base-sha"
    assert state["head"] == "head-sha"
    assert state["tests_commit"] == "tests-sha"
    assert state["writer_vendor"] == "vendor-a"
    assert state["findings"] == ["finding one"]
    assert rules.read_state(comment) == state


def test_read_state_raises_without_a_state_line() -> None:
    with pytest.raises(ValueError, match="no chain state"):
        rules.read_state("Blocked without machine-readable state")


def test_done_comment_names_outcome_vendor_and_head_commit() -> None:
    steps = _two_steps()
    move = rules.decide(
        steps,
        "100",
        _chain(head="head-commit-sha"),
        _attempt("plan"),
        _done("OK"),
    )
    comment = rules.done_comment(move)
    assert "OK" in comment
    assert "vendor-a" in comment
    assert "head-commit-sha" in comment


def test_done_event_carries_attempt_fields_outcome_and_commit() -> None:
    steps = _two_steps()
    move = rules.decide(
        steps,
        "100",
        _chain(),
        _attempt("plan", offering="offering-a"),
        _done("OK", commit="commit-sha"),
    )
    assert move.event["step"] == "100"
    assert move.event["class"] == "plan"
    assert move.event["vendor"] == "vendor-a"
    assert move.event["model"] == "model-a"
    assert move.event["offering"] == "offering-a"
    assert move.event["outcome"] == "OK"
    assert move.event["commit"] == "commit-sha"


def test_failed_event_distinguishes_a_scope_breach_from_a_failed_check() -> None:
    steps = _two_steps()
    failed = rules.decide(
        steps, "100", _chain(), _attempt("plan"), Failed("test failed")
    )
    breach = rules.decide(
        steps,
        "100",
        _chain(),
        _attempt("plan"),
        Failed("changed a forbidden file", scope_breach=True),
    )
    failed_text = str(failed.event["failure"])
    breach_text = str(breach.event["failure"])
    assert failed_text != breach_text
    assert "scope" not in failed_text
    assert "scope" in breach_text


def test_vendor_error_event_carries_a_failure() -> None:
    steps = _two_steps()
    move = rules.decide(
        steps,
        "100",
        _chain(),
        _attempt("plan"),
        VendorError("vendor timed out", "2026-01-01T00:10:00Z"),
    )
    assert move.event["failure"]


def test_start_begins_at_base_with_zero_counts() -> None:
    chain = rules.start(3, "coding", "base-sha", "2026-01-01T00:00:00Z")
    assert chain.td == 3
    assert chain.flow == "coding"
    assert chain.base == "base-sha"
    assert chain.head == "base-sha"
    assert chain.sessions == 0
    assert chain.visits == {}
    assert chain.floor == 0
    assert chain.top_tries == 0
    assert chain.vendor_errors == 0
    assert chain.first_queued_at == "2026-01-01T00:00:00Z"
