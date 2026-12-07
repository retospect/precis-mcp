"""todocore.read answers the fields_of group from core records."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import read


@pytest.fixture
def content(content_db: psycopg.Connection[Any]) -> Content:
    for slug, code in (("todo", "td"), ("quest", "qu")):
        # Another test of the session may have committed the toy kind.
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    return Content(content_db, actor=ACTOR)


def test_records_keep_retired_and_live_drops_them(content: Content) -> None:
    parent = content.put("todo", title="parent")
    child = content.put("todo", title="child", parent=parent.id)
    quest = content.put("quest", title="quest")
    content.retire(child.id)
    rows = read.records(content, [child.id, parent.id, quest.id, 0, child.id])
    assert set(rows) == {child.id, parent.id, quest.id}
    assert rows[child.id].retired_at is not None
    assert rows[child.id].parent == parent.id
    assert set(read.live(content, [child.id, parent.id, quest.id])) == {
        parent.id,
        quest.id,
    }
    assert set(read.live(content, [parent.id, quest.id], types=["quest"])) == {quest.id}
    assert read.records(content, []) == {}


def test_priority_reads_the_prio_tag(content: Content) -> None:
    ranked = content.put("todo", title="ranked", tags=["PRIO:2"])
    plain = content.put("todo", title="plain", tags=["topic:x"])
    rows = read.records(content, [ranked.id, plain.id])
    assert read.priority(rows[ranked.id]) == 2
    assert read.priority(rows[plain.id]) is None


def test_meta_joins_data_and_state_under_the_old_names(content: Content) -> None:
    row = content.put("todo", title="t", data={"gate": {"sha": "abc"}})
    content.state(row.id, "factory.pipeline", {"claimed_at": "2026-12-01"})
    content.state(row.id, "quest.tick_count", 3)
    content.state(row.id, "core.auto_check", True)
    (fresh,) = content.get(row.id)
    assert read.meta(fresh) == {
        "gate": {"sha": "abc"},
        "pipeline": {"claimed_at": "2026-12-01"},
        "tick_count": 3,
        "auto_check": True,
    }
    assert read.meta(content.put("todo", title="bare")) == {}


def test_updated_at_takes_the_latest_clock(content: Content) -> None:
    row = content.put("todo", title="t")
    assert read.updated_at(row) == row.created_at
    later = (row.created_at + timedelta(days=1)).astimezone(UTC)
    content.state(row.id, "core.updated_at", later.isoformat())
    (copied,) = content.get(row.id)
    assert read.updated_at(copied) == later
    edited = content.edit(row.id, title="edited")
    assert edited.edited_at is not None
    assert read.updated_at(edited) == max(later, edited.edited_at)
    assert isinstance(read.updated_at(edited), datetime)


def test_metadata_values_read_as_the_old_json_operators(content: Content) -> None:
    row = content.put(
        "todo",
        title="t",
        tags=["STATUS:done", "rescue:x"],
        data={
            "builtin": "watch",
            "budget_usd": 1.5,
            "flag_text": "yes",
            "flag_bool": False,
            "count": "4",
            "parked": {"bb": 1, "a": [1, "x"]},
            "at": "2026-12-01T10:00:00",
        },
    )
    content.state(row.id, "factory.unpark_attempts", 2)
    (fresh,) = content.get(row.id)
    assert read.value(fresh, "parked") == {"bb": 1, "a": [1, "x"]}
    assert read.value(fresh, "missing") is None
    assert read.text(fresh, "builtin") == "watch"
    assert read.text(fresh, "budget_usd") == "1.5"
    assert read.text(fresh, "parked") == '{"a": [1, "x"], "bb": 1}'
    assert read.flag(fresh, "flag_text", False) is True
    assert read.flag(fresh, "flag_bool", True) is False
    assert read.flag(fresh, "missing", True) is True
    assert read.integer(fresh, "count") == 4
    assert read.integer(fresh, "unpark_attempts") == 2
    assert read.integer(fresh, "missing") is None
    assert read.moment(fresh, "at") == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert read.status_values(fresh) == ["done"]
    with pytest.raises(ValueError):
        read.flag(fresh, "builtin", False)
    with pytest.raises(ValueError):
        read.integer(fresh, "budget_usd")
