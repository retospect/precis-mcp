"""Moved callers read core when their kind is on core."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis.errors import BadInput, NotFound
from precis.handlers import todo as todo_handler
from precis.plans import red_waiver, todo_chain
from precis.store import Store
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todo import asks_view, guards, release_view, views, work_view
from precis.todocore import read
from precis.workers import (
    asks_triage,
    dispatch,
    factory_rescue,
    gripe_dispatch,
    gripe_parents,
    gripe_triage,
    planner_guardrails,
    planner_prompt,
)


def test_guards_read_facets_and_builtin_from_core(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    strategic = content.put("todo", title="s", data={guards.META_ROTATION_ROOT: True})
    tactical = content.put(
        "todo", title="t", data={guards.META_WORKER_MINTABLE: "false"}
    )
    plain = content.put("todo", title="p")
    builtin = content.put("todo", title="w", data={"builtin": "watches-root"})
    content_db.commit()
    monkeypatch.setattr(guards, "is_owner", lambda source=None: False)
    for owner_only in (strategic.id, tactical.id):
        with pytest.raises(BadInput):
            guards.check_owner_only_ref(store, owner_only)
    guards.check_owner_only_ref(store, plain.id)
    guards.check_owner_only_ref(store, 2**62)
    with pytest.raises(BadInput, match="watches-root"):
        guards.check_not_builtin(store, builtin.id)
    guards.check_not_builtin(store, plain.id)


def test_workers_read_data_values_from_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    root = content.put(
        "todo",
        title="root",
        data={"schedule": {"cron": "* * * * *"}, "workspace": {"path": "/w"}},
    )
    ticked = content.put(
        "todo",
        title="ticked",
        parent=root.id,
        data={"budget_usd": 2.5, "executor": "ssh_node"},
    )
    content.state(ticked.id, "quest.tick_count", 3)
    tiered = content.put("todo", title="tiered", data={"executor": "ssh_node"})
    content.state(tiered.id, "factory.llm_tier", "low")
    content_db.commit()
    assert planner_guardrails._read_tick_count(store, ticked.id) == 3
    assert planner_guardrails._read_tick_count(store, root.id) == 0
    assert planner_guardrails._read_budget_override(store, ticked.id) == 2.5
    assert todo_handler._inherit_workspace_from_parent(store, root.id) == {"path": "/w"}
    assert todo_handler._inherit_workspace_from_parent(store, ticked.id) is None
    ids = [root.id, ticked.id, tiered.id]
    assert dispatch._cadence_parent_ids(store, ids) == {ticked.id}
    assert dispatch._zero_llm_parent_ids(store, ids) == {ticked.id}


def test_chain_state_reads_parked_and_hold_tags_from_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    build = content.put(
        "todo",
        title="build",
        tags=["STATUS:open", "halt", "rescue:x"],
        data={"parked": {"host": "h", "ref": "r", "state": "saved"}},
    )
    content_db.commit()
    chain = gripe_dispatch.Chain(
        root_id=build.id, gripe_ids=(), build_ids=(build.id,), live=True
    )
    states, _saved, _hub = gripe_dispatch._chain_state(store, chain)
    assert states == f"td{build.id} STATUS:open [halt, rescue:x]"


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    for slug, code in (("todo", "td"), ("quest", "qu"), ("gripe", "gr")):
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


def test_views_and_guards_read_open_tags_and_claims_from_core(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    soon = datetime.now(UTC) + timedelta(hours=1)
    leaf = content.put("todo", title="leaf", tags=["STATUS:open", "halt", "level:2"])
    content.tag(leaf.id, add=["claimed-by:a"], expires_at=soon)
    legacy = content.put("todo", title="legacy", tags=["claimed-by:b"])
    content_db.commit()
    ids = [leaf.id, legacy.id]
    expected = {
        leaf.id: ["claimed-by:a", "halt", "level:2"],
        legacy.id: ["claimed-by:b"],
    }
    assert views._all_open_tags(store, ids) == expected
    assert asks_view._open_tags(store, ids) == expected
    assert work_view._live_claims(store, ids) == {leaf.id}
    monkeypatch.setattr(guards, "is_owner", lambda source=None: False)
    with pytest.raises(BadInput, match="already claimed by 'a'"):
        guards.check_claim_takeover(store, leaf.id, ["claimed-by:z"])
    guards.check_claim_takeover(store, leaf.id, ["claimed-by:a"])
    guards.check_claim_takeover(store, legacy.id, ["claimed-by:z"])
    node = SimpleNamespace(id=leaf.id, status="open", open_tags=["claimed-by:a"])
    now = datetime.now(UTC)
    assert factory_rescue._parent_gate_tag(store, now, node) == "claimed-by:a"
    assert factory_rescue._parent_gate_tag(store, soon, node) is None


def test_gripe_workers_read_clusters_and_route_tag_from_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    routed = content.put(
        "gripe",
        title="g",
        tags=["cluster:core-tags-a", gripe_dispatch.ROUTE_BUILDER_TAG],
    )
    plain = content.put("gripe", title="h", tags=["cluster:core-tags-b"])
    content_db.commit()
    assert {"core-tags-a", "core-tags-b"} <= set(gripe_triage._live_clusters(store))
    assert gripe_dispatch._route_override(store, routed.id)
    assert not gripe_dispatch._route_override(store, plain.id)


def test_work_view_reads_attempts_from_state(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    tried = content.put("todo", title="tried")
    content.state(tried.id, read.ATTEMPT_KEY, 3)
    fresh = content.put("todo", title="fresh")
    content_db.commit()
    assert work_view._attempts(store, [tried.id, fresh.id]) == {tried.id: 3}


def test_status_readers_read_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    root = content.put("todo", title="root", tags=["STATUS:won't-do"])
    mid = content.put("todo", title="mid", parent=root.id, tags=["STATUS:paused"])
    leaf = content.put("todo", title="leaf", parent=mid.id)
    done = content.put("todo", title="done", tags=["STATUS:done"])
    gripe = content.put("gripe", title="g", tags=["STATUS:fixing", "reto:ask"])
    settled = content.put("gripe", title="h", tags=["STATUS:done", "reto:ask"])
    content_db.commit()
    assert views._status_of_many(store, [leaf.id, done.id]) == {
        leaf.id: "open",
        done.id: "done",
    }
    assert gripe_parents._status_map(store, [gripe.id]) == {gripe.id: "fixing"}
    assert red_waiver._gripe_status(store, gripe.id) == "fixing"
    assert red_waiver._gripe_status(store, 2**62) == "open"
    assert asks_triage._slice_status(store, leaf.id) == ("leaf", "open")
    with store.pool.connection() as conn:
        assert todo_chain._all_parts_done(conn, [done.id])
        assert not todo_chain._all_parts_done(conn, [done.id, leaf.id])
        split = {todo_chain.SPLIT_KEY: {"parts": [done.id, leaf.id], "root": 1}}
        assert todo_chain._earlier_split_hold(split, conn) is not None
        split = {todo_chain.SPLIT_KEY: {"parts": [done.id], "root": 1}}
        assert todo_chain._earlier_split_hold(split, conn) is None
        assert factory_rescue._paused(conn, [leaf.id, mid.id])
        assert not factory_rescue._paused(conn, [leaf.id])
        assert gripe_triage._gripe_still_reto(conn, gripe.id)
        assert not gripe_triage._gripe_still_reto(conn, settled.id)
    assert factory_rescue._terminal_ancestor(store, leaf.id) == (root.id, "won't-do")
