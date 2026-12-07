"""Batch-1 callers read core when their kind is on core."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.errors import NotFound
from precis.store import Store
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todo import guards, release_view, work_view
from precis.todocore import read
from precis.workers import asks_triage, factory_rescue, planner_prompt


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    for slug, code in (("todo", "td"), ("quest", "qu")):
        # Another test of the session may have committed the toy kind.
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    return Content(content_db, actor=ACTOR)


def test_ask_blocks_target_must_be_a_live_todo_on_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    live = content.put("todo", title="slice")
    gone = content.put("todo", title="gone")
    quest = content.put("quest", title="quest")
    content.retire(gone.id)
    content_db.commit()
    guards.check_ask_blocks_target(store, live.id, self_id=None)
    for wrong in (gone.id, quest.id, 2**62):
        with pytest.raises(NotFound):
            guards.check_ask_blocks_target(store, wrong, self_id=None)


def test_views_read_priority_and_todo_rows_from_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    root = content.put("todo", title="root", tags=["PRIO:2"])
    leaf = content.put("todo", title="leaf", parent=root.id, data={"op": "x"})
    content.state(leaf.id, "factory.pipeline", {"stage": "build"})
    content_db.commit()
    assert work_view._prios_for(store, [root.id, leaf.id]) == {
        root.id: 2,
        leaf.id: None,
    }
    row = release_view._todo_rows(store, [leaf.id])[leaf.id]
    assert (row["parent_id"], row["kind"], row["title"]) == (root.id, "todo", "leaf")
    assert row["meta"] == {"op": "x", "pipeline": {"stage": "build"}}
    assert row["created_at"] <= row["updated_at"]


def test_workers_read_parents_and_titles_from_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    root = content.put("todo", title="root")
    mid = content.put("todo", title="mid", parent=root.id)
    leaf = content.put("todo", title="leaf", parent=mid.id)
    content_db.commit()
    assert factory_rescue._ancestor_ids(content_db, leaf.id) == [mid.id, root.id]
    assert asks_triage._parent(store, leaf.id) == (mid.id, "mid")
    assert asks_triage._parent(store, root.id) is None
    assert planner_prompt._load_ref_body(store, leaf.id).startswith("leaf")
    content.retire(mid.id)
    content_db.commit()
    assert asks_triage._parent(store, leaf.id) is None
