"""Moved callers read core when their kind is on core."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis.errors import BadInput, NotFound
from precis.handlers import gripe as gripe_handler
from precis.handlers import todo as todo_handler
from precis.plans import red_waiver, release, templates, todo_chain
from precis.store import Store
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todo import (
    asks_view,
    blocked,
    guards,
    release_view,
    views,
    work_gripes,
    work_view,
)
from precis.todocore import check, links, read
from precis.workers import (
    asks_triage,
    dispatch,
    factory_rescue,
    gripe_dispatch,
    gripe_parents,
    gripe_triage,
    planner_guardrails,
    planner_prompt,
    release_test_fixes,
)
from precis.workers.job_types import plan_dispatch, run_slice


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


@pytest.mark.parametrize("bubble", ["child-failed", "child-failed:1"])
def test_chain_state_reads_parked_and_hold_tags_from_core(
    store: Store, content: Content, content_db: psycopg.Connection[Any], bubble: str
) -> None:
    build = content.put(
        "todo",
        title="build",
        tags=["STATUS:open", "halt", "rescue:x", bubble, "child-failed-final"],
        data={"parked": {"host": "h", "ref": "r", "state": "saved"}},
    )
    content_db.commit()
    chain = gripe_dispatch.Chain(
        root_id=build.id, gripe_ids=(), build_ids=(build.id,), live=True
    )
    states, _saved, _hub = gripe_dispatch._chain_state(store, chain)
    assert states == f"td{build.id} STATUS:open [{bubble}, halt, rescue:x]"


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    for slug, code in (("todo", "td"), ("quest", "qu"), ("gripe", "gr")):
        # Another test of the session may have committed the toy kind.
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    link_type_put(content_db, slug="blocked-by")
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


@pytest.mark.parametrize("kind", ["todo", "gripe"])
def test_blocked_readers_use_source_kind_and_core_links(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    source = content.put(kind, title="source")
    active = content.put("gripe", title="active")
    dropped = content.put("todo", title="dropped", tags=["STATUS:won't-do"])
    done = content.put("todo", title="done", tags=["STATUS:done"])
    gone = content.put("todo", title="gone", tags=["STATUS:done"])
    free = content.put(kind, title="free")
    for row in (active, dropped, done, gone):
        content.link(source.id, "blocked-by", row.id)
    content.retire(gone.id)
    content_db.commit()
    # Only the source kind is on core; the target's kind cannot select the read.
    monkeypatch.setattr(read, "on_core", lambda queried: queried == kind)
    ids = [source.id, free.id]
    assert blocked.open_blocked_by(store, ids, kind=kind) == {
        source.id: (("gripe", active.id),)
    }
    assert blocked.dispatch_blocked_by(store, ids, kind=kind) == {source.id}
    assert blocked.undone_blocked_by(store, ids, kind=kind) == {source.id}
    assert blocked.open_blocked_by(store, [], kind=kind) == {}
    content.tag(active.id, add=["STATUS:done"])
    content_db.commit()
    assert blocked.dispatch_blocked_by(store, ids, kind=kind) == set()
    assert blocked.undone_blocked_by(store, ids, kind=kind) == {source.id}


def test_close_cascade_counts_core_blockers_of_each_referrer_kind(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed = content.put("gripe", title="closed", tags=["STATUS:done"])
    source = content.put("todo", title="source", tags=["STATUS:blocked"])
    other = content.put("gripe", title="other")
    active = content.put("todo", title="active")
    for row in (source, other):
        content.link(row.id, "blocked-by", closed.id)
    content_db.commit()
    body = gripe_handler.todorows_body
    for name in ("latest_gripe_comment", "matching_comment", "latest_visible_comment"):
        monkeypatch.setattr(body, name, lambda *args, **kw: None)
    monkeypatch.setattr(body, "next_positive_ord", lambda *args, **kw: (1,))
    monkeypatch.setattr(store.chunks, "insert_chunks", Mock())
    added = Mock()
    monkeypatch.setattr(store, "add_tag", added)
    monkeypatch.setattr(
        gripe_handler.todorows_tree,
        "live_incoming_relations",
        lambda *args, **kw: [
            (source.id, "blocked-by", "todo"),
            (other.id, "blocked-by", "gripe"),
        ],
    )
    monkeypatch.setattr(
        gripe_handler.todorows_tree, "live_waiting_records", lambda *args, **kw: []
    )
    kinds: set[str] = set()

    def gate(kind: str) -> bool:
        kinds.add(kind)
        return True

    monkeypatch.setattr(read, "on_core", gate)
    with store.pool.connection() as conn:
        gripe_handler.gripe_close_cascade(store, closed.id, "done", conn=conn)
    assert kinds == {"todo", "gripe"}
    assert added.call_count == 1 and added.call_args.args[0] == source.id
    content.link(source.id, "blocked-by", active.id)
    content_db.commit()
    added.reset_mock()
    with store.pool.connection() as conn:
        gripe_handler.gripe_close_cascade(store, closed.id, "done", conn=conn)
    added.assert_not_called()


def test_release_approval_reads_core_links(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    source = content.put("todo", title="source")
    approval = content.put("todo", title="approval", data={"ask": {"kind": "approval"}})
    ruling = content.put("todo", title="ruling", data={"ask": {"kind": "ruling"}})
    gone = content.put("todo", title="gone", data={"ask": {"kind": "approval"}})
    for row in (approval, ruling, gone):
        content.link(source.id, "blocked-by", row.id)
    content.retire(gone.id)
    content_db.commit()
    assert release._approval_asks(store, source.id) == [approval.id]
    assert release._approval_asks(store, ruling.id) == []


def test_factory_rescue_reads_core_blockers_and_ask_rows(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = content.put("todo", title="source")
    free = content.put("todo", title="free")
    ask = content.put("todo", title="ask", data={"ask": None, "rescue_cls": "retry"})
    tagged = content.put("todo", title="in rescue (tagged)", tags=["ask-user"])
    settled = content.put(
        "todo", title="settled", data={"ask": {}}, tags=["STATUS:done"]
    )
    for row in (ask, tagged, settled):
        content.link(source.id, "blocked-by", row.id)
    content_db.commit()
    assert factory_rescue._held_db(store, source.id) == "blocked-by a live node"
    assert factory_rescue._held_db(store, free.id) is None
    with store.pool.connection() as conn:
        assert factory_rescue._episode_ask(conn, source.id, ask.created_at) == ask.id
        assert (
            factory_rescue._episode_ask(conn, source.id, settled.created_at)
            == settled.id
        )
        assert (
            factory_rescue._episode_ask(
                conn, source.id, settled.created_at + timedelta(seconds=1)
            )
            is None
        )
        assert factory_rescue._open_class_ask(conn, source.id, "retry") == ask.id
        assert factory_rescue._open_class_ask(conn, source.id, "tagged") == tagged.id
        assert factory_rescue._open_class_ask(conn, source.id, "absent") is None
    # The rest of the loader still reads old rows; only its link read moves.
    monkeypatch.setattr(
        factory_rescue, "_fetch_subtree", lambda *args: [{"id": source.id, "depth": 0}]
    )
    plan = factory_rescue._subtree_plan(store, source.id)
    assert [
        (b.id, b.status, b.is_ask, b.created_at) for b in plan.blockers[source.id]
    ] == [
        (row.id, status, True, row.created_at)
        for row, status in ((ask, "open"), (tagged, "open"), (settled, "done"))
    ]


def test_plan_dispatch_reads_core_ask_and_pending_land_rows(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = content.put("todo", title="source")
    held = content.put(
        "todo",
        title="held",
        data={"pending_land": {}, "ask": None},
        tags=["STATUS:done"],
    )
    plain = content.put("todo", title="plain")
    for row in (held, plain):
        content.link(source.id, "blocked-by", row.id)
    content_db.commit()
    monkeypatch.setattr(
        plan_dispatch, "_fetch_subtree", lambda *args: [{"id": source.id, "depth": 0}]
    )
    plan = plan_dispatch._load(store, [source.id])
    assert [
        (b.id, b.status, b.is_ask, b.pending_land, b.created_at)
        for b in plan.blockers[source.id]
    ] == [
        (held.id, "done", True, True, held.created_at),
        (plain.id, "open", False, False, plain.created_at),
    ]


def test_run_slice_reads_both_core_digest_op_forms(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    source = content.put("todo", title="source")
    scalar = content.put("todo", title="scalar", data={"op": "ci_red_digest"})
    structured = content.put(
        "todo",
        title="structured",
        data={"op": {"type": "ci_red_digest"}},
        tags=["STATUS:done"],
    )
    wrong_kind = content.put("gripe", title="wrong kind", data={"op": "ci_red_digest"})
    gone = content.put("todo", title="gone", data={"op": "ci_red_digest"})
    for row in (scalar, structured, wrong_kind, gone):
        content.link(source.id, "blocked-by", row.id)
    content.retire(gone.id)
    content_db.commit()
    assert run_slice._blocked_by_ci_digest(store, source.id) == [
        scalar.id,
        structured.id,
    ]
    assert run_slice._blocked_by_ci_digest(store, scalar.id) == []


@pytest.mark.parametrize("kind", ["todo", "gripe"])
def test_asks_counts_core_dependents_by_queried_kind(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    ask = content.put(kind, title="ask")
    live = content.put("todo", title="live")
    default_open = content.put("gripe", title="default open")
    closed = content.put("todo", title="closed", tags=["STATUS:done"])
    gone = content.put("todo", title="gone")
    for row in (live, default_open, closed, gone):
        content.link(row.id, "blocked-by", ask.id)
    content.retire(gone.id)
    content_db.commit()
    monkeypatch.setattr(read, "on_core", lambda queried: queried == kind)
    assert asks_view._blocked_counts(store, [ask.id, closed.id], kind=kind) == {
        ask.id: 2
    }


def test_red_waiver_reads_transitive_core_sibling_dependents(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    parent = content.put("todo", title="parent")
    digest = content.put("todo", title="digest", parent=parent.id)
    done = content.put("todo", title="done", parent=parent.id, tags=["STATUS:done"])
    fix = content.put("todo", title="fix", parent=parent.id)
    poll = content.put("todo", title="poll", parent=parent.id)
    elsewhere = content.put("todo", title="elsewhere")
    for source, target in ((done, digest), (fix, done), (poll, fix), (elsewhere, poll)):
        content.link(source.id, "blocked-by", target.id)
    content_db.commit()
    assert red_waiver.iteration_nodes(store, digest.id) == [fix.id, poll.id]


def test_release_fix_clusters_carries_core_dependents_into_new_links(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = content.put("todo", title="loop")
    digest = content.put("todo", title="digest", parent=loop.id)
    fix = content.put("todo", title="fix", parent=loop.id)
    waiter = content.put("todo", title="waiter")
    gone = content.put("todo", title="gone")
    extra = content.put("todo", title="extra", parent=loop.id)
    for row in (waiter, gone):
        content.link(row.id, "blocked-by", fix.id)
    content.retire(gone.id)
    content_db.commit()
    monkeypatch.setattr(
        store,
        "get_ref",
        lambda **kw: SimpleNamespace(parent_id=loop.id, meta={}, title="fix"),
    )
    minter = SimpleNamespace(node=Mock(return_value=extra.id), ids={})
    monkeypatch.setattr(templates, "_Minter", lambda *args: minter)
    monkeypatch.setattr(release, "plan_root", lambda *args: loop.id)
    monkeypatch.setattr(templates, "finish_mint", lambda *args, **kw: True)
    add_link = Mock()
    monkeypatch.setattr(store, "add_link", add_link)
    # The dependents now read core, but the template still writes its links
    # and reads the fix through the old store: it refuses on core until the
    # release-fix template moves (the core mint's _not_on_core list).
    with pytest.raises(BadInput, match="not on core yet"):
        templates.mint_release_fix_clusters(store, digest.id, fix.id, ["extra"])
    add_link.assert_not_called()


def test_gripe_board_passes_its_source_kind_to_core_blockers(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = content.put("gripe", title="source")
    blocker = content.put("todo", title="blocker")
    content.link(source.id, "blocked-by", blocker.id)
    content_db.commit()
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "gripe")
    monkeypatch.setattr(store, "ref_tags_bulk", lambda *args: {})
    monkeypatch.setattr(work_gripes, "_lanes", lambda *args: {})
    refs: Any = [source]
    assert work_gripes._rows(store, refs)[0].after == (f"td{blocker.id}",)


def test_work_view_reads_core_todo_blockers(
    store: Store, content: Content, content_db: psycopg.Connection[Any]
) -> None:
    source = content.put("todo", title="source")
    blocker = content.put("gripe", title="blocker")
    content.link(source.id, "blocked-by", blocker.id)
    content_db.commit()
    assert work_view._open_blockers(store, [source.id]) == {
        source.id: (("gripe", blocker.id),)
    }


def test_gripe_dispatch_rechecks_core_gripe_links_before_minting(
    store: Store,
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = content.put("gripe", title="source")
    target = content.put("todo", title="target")
    content.link(source.id, "blocked-by", target.id)
    content_db.commit()
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(gripe_dispatch.jobapi, "SWITCH_BLOCKERS", {})
    seen_kinds: list[str] = []
    real_blocked = gripe_dispatch.dispatch_blocked_by

    def spy_blocked(*args: Any, **kwargs: Any) -> set[int]:
        seen_kinds.append(kwargs["kind"])
        return real_blocked(*args, **kwargs)

    monkeypatch.setattr(gripe_dispatch, "dispatch_blocked_by", spy_blocked)
    for module, name, value in (
        (gripe_dispatch, "gripe_dispatch_enabled", True),
        (plan_dispatch, "read_only_reason", None),
        (gripe_dispatch, "resolve_moot_gripes", []),
        (release_test_fixes, "ownership", None),
        (release_test_fixes, "resolve_carried_gripes", []),
        (gripe_dispatch, "_run_breaker", []),
        (gripe_dispatch, "chains", []),
        (gripe_dispatch, "sweep_stalled", []),
        (plan_dispatch, "enqueue_roots", []),
        (gripe_dispatch, "build_queue_supply", (1, 0)),
        (gripe_dispatch, "max_parked", 10),
        (gripe_dispatch.psettings, "get_int", 1),
        (gripe_dispatch, "_note_unsupported_projects", None),
        (gripe_dispatch._lanes, "deny_paths_for", []),
        (gripe_dispatch._governs, "governed_skill_paths", []),
    ):
        monkeypatch.setattr(module, name, Mock(return_value=value))
    monkeypatch.setattr(
        gripe_dispatch,
        "_candidate_picks",
        lambda *args, waiver, **kw: (
            [] if waiver else [SimpleNamespace(gripe_id=source.id)]
        ),
    )
    mint = Mock()
    monkeypatch.setattr(gripe_dispatch, "mint_gripe_fix_direct", mint)
    result = gripe_dispatch.run_gripe_dispatch_pass(store)
    assert seen_kinds == ["gripe"]
    assert result.extra["held"] == [source.id]
    assert (result.claimed, result.ok, result.failed) == (1, 0, 0)
    mint.assert_not_called()


@pytest.mark.parametrize("kind", ["todo", "gripe"])
def test_shared_blocker_gate_and_adapter_without_database(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Exercise the shared adapter and caller gates with a Content double."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    target = SimpleNamespace(
        id=2,
        type="todo",
        title="ask",
        created_at=now,
        retired_at=None,
        data={"ask": None, "pending_land": {}},
        state={},
        tags=[],
    )
    edge = SimpleNamespace(id=1, src=1, dst=2)
    core = Mock(spec=Content)
    core.links.return_value = [edge]
    core.get.return_value = [target]
    monkeypatch.setattr(read, "on_core", lambda queried: queried == kind)
    monkeypatch.setattr(read, "reader", lambda conn: core)
    store = MagicMock()
    assert blocked.open_blocked_by(store, [1], kind=kind) == {1: (("todo", 2),)}
    assert blocked.dispatch_blocked_by(store, [1], kind=kind) == {1}
    assert blocked.undone_blocked_by(store, [1], kind=kind) == {1}
    expected = [(1, 2, now, True, False, None, True)]
    assert links.blocker_asks(core, [1], land=True) == expected
    assert (
        check.CHECKS["tree.blockers_with_ask_status_and_pending_land"].new(
            core, {"ref_ids": [1]}
        )
        == expected
    )
    assert links.blocker_asks(core, [1]) == [expected[0][:-1]]
    # With the queried kind off, the old reader still answers the same helper.
    monkeypatch.setattr(read, "on_core", lambda queried: False)
    old = Mock(return_value=[(1, "gripe", 3)])
    monkeypatch.setattr(blocked.todorow_tree, "open_blocker_targets", old)
    assert blocked.open_blocked_by(store, [1], kind=kind) == {1: (("gripe", 3),)}
    old.assert_called_once()


def test_row_locked_helpers_keep_old_blocker_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    reader = Mock(side_effect=AssertionError("held read reached core"))
    monkeypatch.setattr(read, "reader", reader)
    conn = Mock()
    store = Mock()
    store.tags_for.return_value = []
    monkeypatch.setattr(templates, "_ancestors", lambda *args: [2])
    land = Mock(return_value=[(3, "done", True)])
    targets = Mock(side_effect=[[(3,)], []])
    asks = Mock(return_value=[(4,)])
    monkeypatch.setattr(
        templates.treerow, "blockers_with_status_and_pending_land", land
    )
    monkeypatch.setattr(templates.treerow, "blocked_by_targets", targets)
    monkeypatch.setattr(
        factory_rescue.todorows_tree, "nonterminal_ask_blocker_ids", asks
    )
    assert (
        templates._inherited_hold(store, conn, 1)
        == "td2 is blocked-by td3, which is done but its land is still held"
    )
    assert templates._waits_on(conn, [1], [3]) == 3
    assert factory_rescue._live_ask_blockers(conn, 1) == [4]
    land.assert_called_once()
    targets.assert_called_once()
    asks.assert_called_once()
    reader.assert_not_called()


def test_gripe_parent_fold_keeps_blocker_read_under_old_row_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    reader = Mock(side_effect=AssertionError("held read reached core"))
    monkeypatch.setattr(read, "reader", reader)
    store = MagicMock()
    locked = Mock(return_value=[(1, {"ask": {"kind": "ruling"}})])
    monkeypatch.setattr(gripe_parents.todorows_locks, "live_open_ask_metadata", locked)
    old = Mock(side_effect=RuntimeError("old blocker read"))
    monkeypatch.setattr(gripe_parents.todorows_tree, "live_gripe_blockers", old)
    with pytest.raises(RuntimeError, match="old blocker read"):
        gripe_parents._write_ask_matches(
            store, 1, [{"id": 2, "kind": "todo", "sim": 1.0}]
        )
    locked.assert_called_once()
    old.assert_called_once()
    reader.assert_not_called()
