"""todocore.tags answers the tag readers from core records."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import tags


@pytest.fixture
def content(content_db: psycopg.Connection[Any]) -> Content:
    for slug, code in (("todo", "td"), ("gripe", "gr")):
        # Another test of the session may have committed the toy kind.
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    return Content(content_db, actor=ACTOR)


def test_closed_axes_are_upper_case_prefixes_and_alert_state() -> None:
    assert tags.closed("STATUS:done") and tags.closed("PRIO:2")
    assert tags.closed("alert-state:firing")
    for open_value in ("halt", "claimed-by:w", "cluster:x", "rescue:review", ":x"):
        assert not tags.closed(open_value), open_value


def test_open_tags_leave_out_closed_axes(content: Content) -> None:
    a = content.put(
        "todo", title="a", tags=["STATUS:open", "PRIO:1", "halt", "level:2"]
    )
    b = content.put("todo", title="b", tags=["STATUS:done"])
    assert tags.open_tags(content, [a.id, b.id, 2**62]) == {a.id: ["halt", "level:2"]}
    assert tags.has_open(content, a.id, "halt")
    assert not tags.has_open(content, a.id, "STATUS:open")
    assert not tags.has_open(content, 2**62, "halt")


def test_claims_need_a_future_expiry(content: Content) -> None:
    soon = datetime.now(UTC) + timedelta(hours=1)
    later = soon + timedelta(hours=1)
    leased = content.put("todo", title="leased")
    content.tag(leased.id, add=["claimed-by:a"], expires_at=soon)
    content.tag(leased.id, add=["claimed-by:b"], expires_at=later)
    legacy = content.put("todo", title="legacy", tags=["claimed-by:c"])
    assert tags.claimed(content, [leased.id, legacy.id]) == {leased.id}
    assert tags.other_claim(content, leased.id, "claimed-by:a") == "claimed-by:b"
    assert tags.other_claim(content, leased.id, "claimed-by:z") == "claimed-by:a"
    assert tags.other_claim(content, legacy.id, "claimed-by:z") is None
    now = datetime.now(UTC)
    assert tags.latest_claim(content, leased.id, now) == "claimed-by:b"
    assert tags.latest_claim(content, leased.id, later) is None
    assert tags.latest_claim(content, legacy.id, now) is None


def test_next_attempt_is_one_past_the_burned_count(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    from precis.todocore import read, write

    fresh = content.put("todo", title="fresh", tags=["attempt:4"])
    assert tags.next_attempt(fresh) == 1
    content_db.commit()
    assert write.burn_attempt(content_db, fresh.id) == 1
    assert write.burn_attempt(content_db, fresh.id) == 2
    row = read.one(content, fresh.id)
    assert row is not None and read.attempt(row) == 2
    assert tags.next_attempt(row) == 3


def test_clusters_are_the_slugs_on_live_gripes(content: Content) -> None:
    content.put("gripe", title="g1", tags=["cluster:zeta-tags", "cluster:alpha-tags"])
    gone = content.put("gripe", title="g2", tags=["cluster:gone-tags"])
    content.retire(gone.id)
    content.put("todo", title="t", tags=["cluster:todo-tags"])
    found = tags.clusters(content)
    assert {"alpha-tags", "zeta-tags"} <= set(found)
    assert not {"gone-tags", "todo-tags"} & set(found)
    assert found == sorted(found)
