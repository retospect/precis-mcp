"""Core dispatch scores preserve the SQL arithmetic and its fallback rules."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp_dispatch_pg import Content

from precis.todocore import check
from precis.todocore.score import score

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _content(
    *,
    severity: Any = None,
    stamped: Any = None,
    age: float = 0,
    dups: int = 0,
    tags: tuple[str, ...] = (),
    state: dict[str, Any] | None = None,
) -> Content:
    row = SimpleNamespace(
        id=1,
        created_at=NOW - timedelta(days=age),
        data={"dispatch_score": stamped},
        state={"factory.dispatch": {"severity": severity}, **(state or {})},
        tags=list(tags),
    )

    def get(ids: list[int], **kwargs: Any) -> list[Any]:
        assert kwargs == {"follow": False}
        return [row] if 1 in ids else []

    def links(id: int, *, types: str) -> list[Any]:
        assert id == 1 and types == "supersedes"
        return [object() for _ in range(dups)]

    return cast(Content, SimpleNamespace(get=get, links=links))


@pytest.mark.parametrize(
    ("severity", "expected"),
    [
        (1, 1.0),
        (0, 0.0),
        ("003", 3.0),
        (-1, 7.0),
        (1.0, 7.0),
        ("1.0", 7.0),
        ("-1", 7.0),
        (True, 7.0),
        ("٣", 7.0),
        (None, 7.0),
    ],
)
def test_severity_follows_the_sql_digit_predicate(
    severity: Any, expected: float
) -> None:
    assert score(_content(severity=severity, stamped=7), 1, NOW) == pytest.approx(
        expected
    )


def test_supersedes_and_capped_age_multiply_severity() -> None:
    assert score(_content(severity=2, dups=2, age=7), 1, NOW) == pytest.approx(12)
    assert score(_content(severity=2, dups=2, age=70), 1, NOW) == pytest.approx(24)
    assert score(_content(severity=2, age=-7), 1, NOW) == pytest.approx(0)
    assert score(_content(severity=2, age=-14), 1, NOW) == pytest.approx(-2)


def test_stored_score_fallback_and_unscored_default() -> None:
    assert score(_content(), 1, NOW) == pytest.approx(1)
    assert score(_content(stamped="3.5", age=100, dups=8), 1, NOW) == pytest.approx(3.5)
    with pytest.raises(ValueError):
        score(_content(stamped="wrong"), 1, NOW)
    assert score(_content(), 2, NOW) is None


@pytest.mark.parametrize(
    ("priority", "expected"), [(1, 4), (3, 2), (5, 1), (8, 2**-1.5)]
)
def test_priority_is_a_multiplier(priority: int, expected: float) -> None:
    assert score(_content(tags=(f"PRIO:{priority}",)), 1, NOW) == pytest.approx(
        expected
    )


def test_showstopper_and_factory_tags_multiply_once_each() -> None:
    assert score(_content(tags=("showstopper",)), 1, NOW) == pytest.approx(2)
    for tags in (
        ("cluster:dark-factory",),
        ("thread:factory",),
        ("cluster:dark-factory", "thread:factory"),
    ):
        assert score(_content(tags=tags), 1, NOW) == pytest.approx(3)
        assert score(
            _content(tags=(*tags, "showstopper", "PRIO:1")), 1, NOW
        ) == pytest.approx(24)


def test_state_dispatch_takes_precedence_over_a_stale_data_key() -> None:
    content = _content(severity=2)
    row = content.get([1], follow=False)[0]
    assert isinstance(row.data, dict)
    row.data["dispatch"] = {"severity": 5}
    assert score(content, 1, NOW) == pytest.approx(2)


def test_score_check_samples_gripes_and_todos_only_and_uses_relative_tolerance() -> (
    None
):
    inputs = check.Inputs(
        copied_at=NOW,
        open_todos=[1],
        terminal_todos=[2],
        open_gripes=[3],
        closed_gripes=[4],
        memories=[5],
    )
    case = check.CHECKS["data.record_score"]
    assert [call["ref_id"] for call in case.calls(inputs)] == [
        3,
        4,
        1,
        2,
        *check.MISSING_IDS,
    ]
    assert case.equal((1.0,), (1.0 + 1e-10,))
    assert not case.equal((1.0,), (1.0 + 1e-8,))
    assert not case.equal((0.0,), (1e-20,))
    assert case.equal(None, None)
    assert not case.equal(None, (1.0,))


def test_age_reason_requires_the_age_delta_to_explain_the_difference() -> None:
    content = _content(severity=2)
    later = NOW + timedelta(seconds=2)
    old, new = (score(content, 1, NOW),), (score(content, 1, later),)
    call = {
        "ref_id": 1,
        "_score_now": NOW,
        "_score_read_at": later,
        "_score_elapsed": 2.1,
    }
    # The age reason alone; the check chains it with the post-copy and
    # supersedes reasons (tested in test_todorows_diff).
    reason: Any = check._score_age_moved
    assert reason(None, call, old, new, content, None) == (
        "age moved between the two reads"
    )
    assert reason(None, call, (3,), new, content, None) is None
    assert reason(None, call, old, (4,), content, None) is None
    assert reason(None, {**call, "_score_elapsed": 1}, old, new, content, None) is None


def test_score_comparison_counts_near_equal_floats_as_equal() -> None:
    case = check.Check(
        "score",
        lambda inputs: [{"ref_id": 1}],
        lambda conn, call: (2.0,),
        lambda content, call: (2.0 + 1e-10,),
        equal=check.CHECKS["data.record_score"].equal,
    )
    connection = SimpleNamespace(transaction=nullcontext)
    outcome = check.compare(case, connection, None, check.Inputs(copied_at=NOW))  # type: ignore[arg-type]
    assert outcome.equal == 1 and outcome.clean
