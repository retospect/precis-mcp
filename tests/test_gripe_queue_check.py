"""The ``queues.dispatchable_gripes`` check of ``scripts/todorows-diff``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis.store import Store
from precis.testing.content import (
    ACTOR,
    register_type,
    registry_rows,
    seed_age,
    seed_tag_set_at,
)

pytestmark = pytest.mark.db

SETTLED = timedelta(hours=1)


def test_the_diff_check_reads_both_layouts_and_names_what_differs(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    """Core holds a settled gripe the (empty) old tables do not: the check
    runs both reads without error and reports it, not as an expected copy
    difference."""
    from precis.todocore import check

    types = registry_rows(content_db)
    for slug, code in (("todo", "td"), ("gripe", "gr"), ("gripe_comment", "gcm")):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    edges = registry_rows(content_db, links=True)
    for slug in ("related-to", "blocked-by", "fixes"):
        if slug not in edges:
            link_type_put(content_db, slug=slug)
    core = Content(content_db, actor=ACTOR)
    row = core.put(
        "gripe", title="probe", text="the report", tags=["STATUS:triaged", "fix:code"]
    )
    seed_age(content_db, record=row.id, by=SETTLED)
    seed_age(content_db, record=row.id, by=SETTLED, namespace="STATUS")
    seed_tag_set_at(
        content_db, record=row.id, tag="fix:code", at=datetime.now(UTC) - SETTLED
    )

    outcome = check.compare(
        check.CHECKS["queues.dispatchable_gripes"],
        content_db,
        core,
        check.Inputs(copied_at=datetime.now(UTC)),
    )

    assert outcome.errors == 0, outcome.error_examples
    assert outcome.calls == 4
    assert outcome.equal == 2 and outcome.unexpected == 2
    assert not outcome.expected


def test_the_diff_check_names_a_gripe_held_from_its_own_end() -> None:
    from precis.todocore import check

    rows = [(1, "a", 5.0, False), (2, "b", 3.0, False)]
    assert check._same_picks(rows, rows)
    assert not check._same_picks(rows, rows[:1])
    # Changing title or waiver with the same score is NOT equal.
    assert not check._same_picks([(1, "a", 5.0, False)], [(1, "changed", 5.0, False)])
    assert not check._same_picks([(1, "a", 5.0, False)], [(1, "a", 5.0, True)])
    assert not check._same_picks([(1, "a", 5.0, False)], [(1, "changed", 5.0, True)])
    # Changing score from 5 to 500 is NOT equal and NOT a tied-score reorder.
    assert not check._same_picks([(1, "a", 5.0, False)], [(1, "a", 500.0, False)])
    assert not check._same_ids_other_order(
        [(1, "a", 5.0, False)], [(1, "a", 500.0, False)]
    )
    tied = [(1, "a", 5.0, False), (2, "b", 5.0, False)]
    assert check._same_ids_other_order(tied, tied[::-1])
    assert not check._same_ids_other_order(tied, tied)
    assert not check._same_ids_other_order(rows, rows[::-1])
    # Reordering when a field changed (score, title, or waiver) is rejected.
    assert not check._same_ids_other_order(
        tied, [(2, "b", 500.0, False), (1, "a", 5.0, False)]
    )
    assert not check._same_ids_other_order(
        tied, [(2, "b", 5.0, False), (1, "changed", 5.0, False)]
    )
    assert not check._same_ids_other_order(
        tied, [(2, "b", 5.0, False), (1, "a", 5.0, True)]
    )
    # Different waiver flags at the same score are NOT a tie.
    waiver_split = [(1, "a", 5.0, True), (2, "b", 5.0, False)]
    assert not check._same_ids_other_order(waiver_split, waiver_split[::-1])


def test_the_moot_check_reads_both_layouts(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    from precis.todocore import check

    types = registry_rows(content_db)
    for slug, code in (("todo", "td"), ("gripe", "gr"), ("gripe_comment", "gcm")):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    core = Content(content_db, actor=ACTOR)
    row = core.put(
        "gripe",
        title="probe",
        text="the report",
        tags=["STATUS:triaged", "origin:ci-watch"],
    )
    seed_age(content_db, record=row.id, by=SETTLED, namespace="STATUS")
    core.put(
        "gripe_comment",
        under=row.id,
        text=f"moot: gr{row.id} already fixed by {'a' * 40} — plan dropped (td1)",
    )

    outcome = check.compare(
        check.CHECKS["queues.moot_gripes_for_recheck"],
        content_db,
        core,
        check.Inputs(copied_at=datetime.now(UTC)),
    )

    assert outcome.errors == 0, outcome.error_examples
    assert outcome.calls == 1 and outcome.unexpected == 1


def _core_with_links(content_db: psycopg.Connection[Any]) -> Content:
    types = registry_rows(content_db)
    for slug, code in (("todo", "td"), ("gripe", "gr"), ("gripe_comment", "gcm")):
        if slug not in types:
            register_type(content_db, type=slug, code=code)
    edges = registry_rows(content_db, links=True)
    for slug in ("related-to", "blocked-by", "fixes"):
        if slug not in edges:
            link_type_put(content_db, slug=slug)
    return Content(content_db, actor=ACTOR)


def test_the_direction_excuse_needs_a_hold_through_the_gripes_own_related_to(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    """A gripe core holds through a ``fixes`` edge is not the copy's direction
    difference; only a related-to hold is."""
    from precis.todocore import check

    core = _core_with_links(content_db)
    fixed = core.put("gripe", title="fixed", tags=["STATUS:triaged"])
    chained = core.put("gripe", title="chained", tags=["STATUS:triaged"])
    hand = core.put("todo", title="hand fix", tags=["STATUS:open"])
    root = core.put("todo", title="chain", tags=["STATUS:open", "plan-root"])
    core.link(hand.id, "fixes", fixed.id)
    core.link(root.id, "related-to", chained.id)
    inputs = check.Inputs(copied_at=datetime.now(UTC))
    call: dict[str, Any] = {"supported": True, "waiver": None}

    def reason(gripe: int) -> str | None:
        old = [(gripe, "t", 1.0, False)]
        return check._dispatchable_reasons(inputs, call, old, [], core, content_db)

    assert reason(fixed.id) is None
    assert reason(chained.id) is not None and "related-to" in str(reason(chained.id))


def test_dispatchable_reasons_rejects_score_and_field_drift(
    store: Store, content_db: psycopg.Connection[Any]
) -> None:
    """Counterexamples for false greens: score 5 -> 500 in the same position,
    title/waiver drift with score unchanged, and mutated surviving rows
    alongside a direction-only omission are all unexpected."""
    from precis.todocore import check

    core = _core_with_links(content_db)
    chained = core.put("gripe", title="chained", tags=["STATUS:triaged"])
    root = core.put("todo", title="chain", tags=["STATUS:open", "plan-root"])
    core.link(root.id, "related-to", chained.id)
    inputs = check.Inputs(copied_at=datetime.now(UTC))
    call: dict[str, Any] = {"supported": True, "waiver": None}

    # Counterexample 1: score changes from 5 to 500 in the same position.
    assert (
        check._dispatchable_reasons(
            inputs,
            call,
            [(10, "a", 5.0, False)],
            [(10, "a", 500.0, False)],
            core,
            content_db,
        )
        is None
    )
    # Counterexample 2: title and waiver change with score unchanged.
    assert not check._same_picks(
        [(10, "a", 5.0, False)], [(10, "other title", 5.0, True)]
    )
    assert (
        check._dispatchable_reasons(
            inputs,
            call,
            [(10, "a", 5.0, False)],
            [(10, "other title", 5.0, True)],
            core,
            content_db,
        )
        is None
    )
    # Direction-only omission with a mutated surviving row must NOT pass.
    assert (
        check._dispatchable_reasons(
            inputs,
            call,
            [(chained.id, "chained", 9.0, False), (10, "a", 5.0, False)],
            [(10, "a", 500.0, False)],
            core,
            content_db,
        )
        is None
    )
    assert (
        check._dispatchable_reasons(
            inputs,
            call,
            [(chained.id, "chained", 9.0, False), (10, "a", 5.0, False)],
            [(10, "other", 5.0, True)],
            core,
            content_db,
        )
        is None
    )
    # Direction-only omission with surviving rows reordered only within a tie passes.
    tied_reason = check._dispatchable_reasons(
        inputs,
        call,
        [
            (chained.id, "chained", 9.0, False),
            (10, "a", 5.0, False),
            (11, "b", 5.0, False),
        ],
        [(11, "b", 5.0, False), (10, "a", 5.0, False)],
        core,
        content_db,
    )
    assert tied_reason is not None and "related-to" in tied_reason


def test_both_sides_of_the_check_read_one_clock(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old side reads the transaction's now(); the core side is handed
    that instant, so a score's age term cannot drift between the reads."""
    from precis.todocore import check, gripe_queue

    core = _core_with_links(content_db)
    seen: list[Any] = []
    real = gripe_queue.dispatchable

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["now"])
        return real(*args, **kwargs)

    monkeypatch.setattr(gripe_queue, "dispatchable", spy)
    call: dict[str, Any] = {"supported": True, "waiver": None}
    check._old_dispatchable(content_db, call)
    clock = content_db.execute("SELECT now()").fetchone()
    assert clock is not None
    check._new_dispatchable(core, call)
    assert seen == [clock[0]] == [call["now"]]
