"""``hold:no-dispatch`` on gripes needs a reason and old holds resurface
(gr761331)."""

from __future__ import annotations

import re
from typing import Any, cast

import pytest

from precis import principal
from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.gripe import GripeHandler
from precis.runtime import PrecisRuntime
from precis.store._secret_scope import viewing_as_authenticated_user
from precis.store.types import Tag
from precis.todo import work_gripes, work_view
from tests._refs import insert_gripe


@pytest.fixture
def gripe(hub: Hub) -> GripeHandler:
    return GripeHandler(hub=hub)


def _new(gripe: GripeHandler) -> int:
    gripe.put(text="hold fixture")
    return int(gripe.store.list_refs(kind="gripe", limit=1)[0].id)


def _age_hold(gripe: GripeHandler, gid: int, days: int) -> None:
    with gripe.store.pool.connection() as conn:
        conn.execute(
            "UPDATE ref_tags SET created_at = now() - make_interval(days => %s) "
            "WHERE ref_id = %s AND tag_id IN "
            "(SELECT tag_id FROM tags WHERE value = 'hold:no-dispatch')",
            (days, gid),
        )


def test_bare_hold_is_refused_with_the_fix_named(gripe: GripeHandler) -> None:
    gid = _new(gripe)
    with pytest.raises(BadInput) as exc:
        gripe.tag(id=gid, add=["hold:no-dispatch"])
    assert '"reason":' in str(exc.value.next)
    assert "hold:no-dispatch" not in {str(t) for t in gripe.store.tags_for(gid)}


def test_hold_spellings_all_need_the_reason(gripe: GripeHandler) -> None:
    """Every accepted spelling of the canonical tag is gated — the
    ``OPEN:`` display form and a case variant included (td765975)."""
    gid = _new(gripe)
    for spelling in ("OPEN:hold:no-dispatch", "hold:No-Dispatch"):
        with pytest.raises(BadInput):
            gripe.tag(id=gid, add=[spelling])
    assert "hold:no-dispatch" not in {str(t) for t in gripe.store.tags_for(gid)}


def test_dateless_reason_is_refused(gripe: GripeHandler) -> None:
    """td765975 review: a nonblank reason with no ``YYYY-MM-DD`` review
    date still lets the hold outlive its cause — the date is when the
    hold comes back up for review."""
    gid = _new(gripe)
    with pytest.raises(BadInput) as exc:
        gripe.tag(id=gid, add=["hold:no-dispatch"], reason="needs a re-brief")
    assert "YYYY-MM-DD" in str(exc.value.next)
    assert "hold:no-dispatch" not in {str(t) for t in gripe.store.tags_for(gid)}


def test_deadline_only_reason_is_refused(gripe: GripeHandler) -> None:
    """td765975 review: ``until 2026-12-01`` is a deadline, not a reason —
    the gate wants the why as well as the until-when, and the date gate's
    own message no longer claims the date lifts the hold."""
    gid = _new(gripe)
    with pytest.raises(BadInput) as exc:
        gripe.tag(id=gid, add=["hold:no-dispatch"], reason="until 2026-12-01")
    assert "why" in str(exc.value)
    assert "hold:no-dispatch" not in {str(t) for t in gripe.store.tags_for(gid)}
    with pytest.raises(BadInput) as exc:
        gripe.tag(id=gid, add=["hold:no-dispatch"], reason="needs a re-brief")
    assert "review" in str(exc.value)
    assert "lifts the hold" not in str(exc.value)


def test_hold_event_lands_once_with_the_reason(gripe: GripeHandler) -> None:
    gid = _new(gripe)
    gripe.tag(
        id=gid,
        add=["hold:no-dispatch"],
        reason="coordinator routing hold, review by 2026-12-01",
    )
    (ev,) = gripe.store.events_for(gid, event="hold")
    assert "coordinator routing hold" in ev.payload["reason"]
    assert ev.payload["review_by"] == "2026-12-01"


def test_batch_hold_records_one_event_per_id(gripe: GripeHandler) -> None:
    """``id=[…]`` re-enters ``tag`` per id — the reason event must not
    double-write (td765975)."""
    ids: list[str | int] = [_new(gripe), _new(gripe)]
    gripe.tag(id=ids, add=["hold:no-dispatch"], reason="re-brief batch, by 2026-12-01")
    for gid in ids:
        (ev,) = gripe.store.events_for(int(gid), event="hold")
        assert "re-brief batch" in ev.payload["reason"]


def test_create_time_hold_is_refused(gripe: GripeHandler) -> None:
    """``put`` carries no ``reason=``, so a filed-held gripe names the
    follow-up tag call instead."""
    with pytest.raises(BadInput):
        gripe.put(text="a gripe filed already held", tags=["hold:no-dispatch"])


def test_reheld_gripe_reads_only_the_new_reason(gripe: GripeHandler) -> None:
    """A hold lifted and re-set never inherits the earlier hold's reason
    (td765975): the listing bounds the event read at the tag row's
    ``created_at``."""
    gid = _new(gripe)
    gripe.tag(
        id=gid,
        add=["hold:no-dispatch"],
        reason="first hold reason, review by 2026-12-01",
    )
    gripe.tag(id=gid, remove=["hold:no-dispatch"])
    gripe.tag(
        id=gid,
        add=["hold:no-dispatch"],
        reason="second hold reason, review by 2026-12-15",
    )
    _age_hold(gripe, gid, 20)
    (row,) = work_gripes.stale_holds(gripe.store).rows
    assert "second" in row.reason
    assert row.review_by == "2026-12-15"


def test_hold_with_reason_lists_after_14_days(gripe: GripeHandler) -> None:
    fresh, old = _new(gripe), _new(gripe)
    for gid in (fresh, old):
        gripe.tag(
            id=gid, add=["hold:no-dispatch"], reason="needs re-brief, by 2026-12-01"
        )
    assert not work_gripes.stale_holds(gripe.store).rows
    _age_hold(gripe, old, 20)
    holds = work_gripes.stale_holds(gripe.store)
    (row,) = holds.rows
    assert row.handle == f"gr{old}"
    assert "needs re-brief" in row.reason
    text = "\n".join(work_gripes.render_stale_holds(holds))
    assert "needs re-brief" in text and row.set_by in text
    assert "holds to review" in gripe.get(id="/open").body


def test_stale_holds_respect_gripe_visibility(gripe: GripeHandler) -> None:
    title = "private hold fixture"
    reason = "private re-brief reason"
    setter = "user:hold-owner"
    gid = insert_gripe(gripe.store, title).id
    with principal.bind(setter):
        gripe.tag(
            id=gid,
            add=["hold:no-dispatch"],
            reason=f"{reason}, review by 2026-12-31",
        )
    gripe.store.add_tag(gid, Tag.open("user_secret:hold-owner"), set_by="agent")
    _age_hold(gripe, gid, 20)

    with viewing_as_authenticated_user("hold-owner"):
        (row,) = work_view.work_model(gripe.store).stale_holds.rows
        assert (row.title, row.set_by) == (title, setter)
        assert reason in row.reason
        assert row.review_by == "2026-12-31"

    with viewing_as_authenticated_user("hold-outsider"):
        assert work_view.work_model(gripe.store).stale_holds == work_gripes.HoldBlock()
        for body in (
            gripe.get(id="/open").body,
            work_view.render_work(gripe.store).body,
        ):
            assert "holds to review" not in body
            for private in (title, reason, setter):
                assert private not in body


def test_stale_holds_report_overflow(gripe: GripeHandler) -> None:
    store = gripe.store
    ids = [insert_gripe(store, f"hold fixture {i}").id for i in range(52)]
    for gid in ids:
        store.add_tag(gid, Tag.open("hold:no-dispatch"), set_by="agent")
        _age_hold(gripe, gid, 20)
    private, oldest, *_, newest = ids
    store.add_tag(private, Tag.open("user_secret:hold-owner"), set_by="agent")
    with viewing_as_authenticated_user("hold-outsider"):
        holds = work_view.work_model(store).stale_holds
        assert len(holds.rows) == 50
        assert holds.hidden == 1
        assert holds.rows[0].handle == f"gr{oldest}"
        assert all(row.handle != f"gr{newest}" for row in holds.rows)
        assert "50 shown, +1 more" in gripe.get(id="/open").body
        assert "50 shown, +1 more" in work_view.render_work(store).body
        assert '"id": "/holds", "offset": 50' in gripe.get(id="/open").body
        page2 = work_gripes.stale_holds(store, page=2)
        assert [r.handle for r in page2.rows] == [f"gr{newest}"]
        assert page2.hidden == 0
        assert f"gr{newest}" in gripe.get(id="/holds", page=2).body
        assert f"gr{newest}" in gripe.get(id="/holds", offset=50).body


def test_review_date_survives_a_long_reason(gripe: GripeHandler) -> None:
    """td765975 review: the display cuts the reason at 160 characters —
    the review date must not hide inside that cut, so it rides its own
    field from the event payload to the rendered line."""
    gid = _new(gripe)
    gripe.tag(
        id=gid,
        add=["hold:no-dispatch"],
        reason="long routing explanation. " * 12 + "review by 2027-01-31",
    )
    _age_hold(gripe, gid, 20)
    block = work_gripes.stale_holds(gripe.store)
    (row,) = block.rows
    assert row.review_by == "2027-01-31"
    text = "\n".join(work_gripes.render_stale_holds(block))
    assert "review by 2027-01-31" in text
    # …and the reason itself is still cut to the display width.
    assert all(len(line) < 300 for line in text.splitlines())


def test_holds_view_honors_page_size_and_refuses_selectors(
    gripe: GripeHandler,
) -> None:
    """td765975 review: ``/holds`` silently ignored ``page_size`` and
    closure bounds — the supported selectors are honored, the
    unsupported ones refused with a next step."""
    ids = [insert_gripe(gripe.store, f"hold fixture {i}").id for i in range(3)]
    for gid in ids:
        gripe.tag(
            id=gid, add=["hold:no-dispatch"], reason="re-brief, review by 2026-12-31"
        )
        _age_hold(gripe, gid, 20)
    body = gripe.get(id="/holds", page_size=1).body
    assert "1 shown, +2 more" in body
    assert '"offset": 1' in body
    # sort is refused at the get door: /holds is not a sortable view and
    # the refusal names where sort does apply.
    with pytest.raises(BadInput) as exc:
        gripe.get(id="/holds", sort="recency")
    assert '"id": "/open"' in str(exc.value.next)
    with pytest.raises(BadInput) as exc:
        gripe.get(id="/holds", closed_since="2026-01-01")
    assert '"id": "/done"' in str(exc.value.next)


def test_review_date_is_calendar_valid_and_bound_to_the_deadline() -> None:
    """td765975 review: an impossible date is no review date, and an
    incident date in the prose never overrides the ``review by`` one."""
    from precis.todo.work_gripes import hold_review_date

    assert hold_review_date("review by 2026-02-30") is None
    assert hold_review_date("2026-12-01") is None
    assert (
        hold_review_date("stalled 2026-11-05, re-brief; review by 2026-12-01")
        == "2026-12-01"
    )
    assert hold_review_date("review by 2026-02-30, until 2026-03-01") == "2026-03-01"


def test_holds_view_refuses_page_size_past_the_cap(gripe: GripeHandler) -> None:
    """td765975 review: a page_size the byte cap could trim would make the
    next page skip rows — the view refuses it instead."""
    with pytest.raises(BadInput) as exc:
        gripe.get(id="/holds", page_size=500)
    assert "page_size" in str(exc.value.next)


def _aged_holds(gripe: GripeHandler, n: int, *, prefix: str) -> list[int]:
    ids = [insert_gripe(gripe.store, f"{prefix} {i}").id for i in range(n)]
    for gid in ids:
        gripe.tag(
            id=gid,
            add=["hold:no-dispatch"],
            reason=f"needs a re-brief after the routing change {gid}, "
            "review by 2026-12-31",
        )
        _age_hold(gripe, gid, 20)
    return ids


def test_holds_offset_selector(gripe: GripeHandler) -> None:
    """td765975 review: ``offset`` resumes the walk at an exact row — the
    continuation a budget-fitted page prints; misuses refuse with a next
    step."""
    ids = _aged_holds(gripe, 3, prefix="offset fixture")
    body = gripe.get(id="/holds", offset=1).body
    assert f"gr{ids[1]}" in body
    assert f"gr{ids[0]}" not in body
    assert "no holds past offset 9" in gripe.get(id="/holds", offset=9).body
    with pytest.raises(BadInput) as exc:
        gripe.get(id="/open", offset=1)
    assert '"/holds"' in str(exc.value.next)
    with pytest.raises(BadInput):
        gripe.get(id="/holds", offset=1, page=2)
    with pytest.raises(BadInput):
        gripe.get(id="/holds", offset=-1)
    with pytest.raises(BadInput):
        gripe.get(id="/holds", offset="two")


def test_holds_offset_validates_page_size(gripe: GripeHandler) -> None:
    """td765975 review: the ``offset`` intercept answers ahead of the
    base's paged route, so ``page_size`` must meet the same parse/refusal
    there as on the paged ``/holds`` route — a string became a TypeError
    at the cap compare, and 0 silently clamped to 1. The mistyped values
    arrive through the dispatcher's extras channel, so the calls cast
    past the declared ``int | None``."""
    _aged_holds(gripe, 2, prefix="offset page_size fixture")
    body = gripe.get(id="/holds", offset=1, page_size=1).body
    assert "1 shown" in body
    # A numeric string parses, exactly as on the paged route.
    assert "1 shown" in gripe.get(id="/holds", offset=1, page_size=cast(Any, "1")).body
    for bad in ("two", 0, -3):
        with pytest.raises(BadInput) as exc:
            gripe.get(id="/holds", offset=1, page_size=cast(Any, bad))
        assert "page_size" in str(exc.value.next)


def _hold_rows(body: str) -> list[str]:
    return [
        m.group(1)
        for ln in body.splitlines()
        if (m := re.match(r"  (gr\d+) since ", ln)) is not None
    ]


def _next_offset(body: str) -> int | None:
    m = re.search(
        r'more holds: get \{"path": "gripe/get", "id": "/holds", "offset": (\d+)\}',
        body,
    )
    return int(m.group(1)) if m else None


def test_holds_pages_fit_the_runtime_budget(
    runtime_with_store: PrecisRuntime, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td765975 review: under a context cap the /holds page — rows plus
    continuation — fits the cap, and the offset continuation resumes at
    the first unshown row: no hold is skipped or shown twice."""
    monkeypatch.setenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "1500")
    handler = GripeHandler(hub=hub)
    ids = _aged_holds(handler, 12, prefix="budget hold fixture")
    seen: list[str] = []
    body = runtime_with_store.dispatch(
        "get", {"kind": "gripe", "id": "/holds"}, fold=True
    )
    while True:
        assert len(body.encode("utf-8")) <= 1500
        rows = _hold_rows(body)
        assert rows and not set(seen) & set(rows)
        seen += rows
        off = _next_offset(body)
        if off is None:
            break
        assert off == len(seen)
        body = runtime_with_store.dispatch(
            "get",
            {"kind": "gripe", "id": "/holds", "__extras__": {"offset": off}},
            fold=True,
        )
    assert seen == [f"gr{gid}" for gid in ids]


def test_open_page_holds_section_fits_the_runtime_budget(
    runtime_with_store: PrecisRuntime, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td765975 review: the stale-hold section appended to /open is fitted
    to the budget the listing leaves — the runtime's byte cut cannot
    decapitate it, and its continuation names the first unshown row."""
    monkeypatch.setenv("PRECIS_TOOL_RESULT_CONTEXT_BYTES", "1800")
    handler = GripeHandler(hub=hub)
    ids = _aged_holds(handler, 8, prefix="open budget hold")
    body = runtime_with_store.dispatch(
        "get", {"kind": "gripe", "id": "/open"}, fold=True
    )
    assert len(body.encode("utf-8")) <= 1800
    off = _next_offset(body)
    assert off is not None, body
    section = _hold_rows(body)
    assert off == len(section)
    assert 0 < len(section) < len(ids)
    rest = runtime_with_store.dispatch(
        "get",
        {"kind": "gripe", "id": "/holds", "__extras__": {"offset": off}},
        fold=True,
    )
    assert section + _hold_rows(rest) == [f"gr{gid}" for gid in ids]
