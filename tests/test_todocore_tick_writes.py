"""Tick writes share one core transaction and never use old content tables."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.event import event_put
from mcp_dispatch_pg.registry import link_type_put

from precis.content import side
from precis.errors import BadInput
from precis.principal import worker_comment_meta
from precis.store import Store
from precis.store.pool import PrecisPool, connection_is_pinned
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import comments, read, write
from precis.workers.job_types import plan_dispatch as tick


def _node(id: int) -> tick._Node:
    return tick._Node(
        id=id,
        kind="todo",
        parent_id=None,
        title="task",
        meta={},
        status="open",
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
        prio=None,
        depth=0,
        root=id,
    )


def _poison(store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "atomic",
        "tx",
        "get_ref",
        "tags_for",
        "insert_ref",
        "stamp_ref_meta",
        "add_tag",
        "remove_tag",
        "add_link",
        "remove_link",
        "append_event",
    ):
        monkeypatch.setattr(
            store, name, Mock(side_effect=AssertionError("old content access"))
        )
    monkeypatch.setattr(
        store,
        "chunks",
        SimpleNamespace(
            insert_chunks=Mock(side_effect=AssertionError("old chunk write")),
            list_chunks_for_ref=Mock(side_effect=AssertionError("old chunk read")),
            replace_body_chunk=Mock(side_effect=AssertionError("old body write")),
        ),
    )


@pytest.fixture
def content(
    store: Store, content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    registered = registry_rows(content_db)
    for slug, code in (
        ("todo", "td"),
        ("gripe", "gr"),
        ("todo_comment", "tcm"),
        ("gripe_comment", "gcm"),
    ):
        if slug not in registered:
            register_type(content_db, type=slug, code=code)
    links = registry_rows(content_db, links=True)
    for relation in ("blocked-by", "related-to"):
        if relation not in links:
            link_type_put(content_db, slug=relation)
    # Production has it from the copy (every old event source is an actor).
    content_db.execute(
        "INSERT INTO core.actor (slug) VALUES (%s) ON CONFLICT DO NOTHING",
        (write.EVENT_ACTOR,),
    )
    monkeypatch.setattr(read, "on_core", lambda kind: kind in {"todo", "gripe"})
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(content_db))
    _poison(store, monkeypatch)
    return Content(content_db, actor=ACTOR)


def test_core_writer_fields_tags_and_piece_types(
    store: Store, content: Content
) -> None:
    todo = content.put("todo", title="task", tags=["STATUS:open", "remove-me"])
    gripe = content.put("gripe", title="problem")
    node = _node(todo.id)
    writer = tick._Writer(store, False)
    writer.stamp_meta(node, {"scope": "widget", "dispatch": {"ready": True}})
    writer.add_tag(node, "hold:brief", node.created_at)
    writer.add_tags(node, ["extra", "child-failed:1"])
    writer.remove_tags(node, ["remove-me", "extra", "child-failed:1"])
    writer.comment(node, "todo note")
    writer.comment_id(gripe.id, "gripe note")
    writer.set_status(node, "done", settled=True)
    row = read.one(content, todo.id)
    assert row is not None
    assert row.data == {"scope": "widget"}
    assert row.state["factory.dispatch"] == {"ready": True}
    assert set(row.tags) == {"STATUS:done", "hold:brief"}
    assert [r.text for r in comments.pieces(content, todo.id, "todo_comment")] == [
        "todo note"
    ]
    pieces = comments.pieces(content, gripe.id, "gripe_comment")
    assert [(r.text, r.data) for r in pieces] == [("gripe note", worker_comment_meta())]


def test_done_event_failure_rolls_back_status(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    todo = content.put("todo", title="task", tags=["STATUS:open"])

    def fail(connection: Any, **kwargs: Any) -> int:
        event_put(connection, **kwargs)
        raise RuntimeError("after event")

    monkeypatch.setattr(side, "event_put", fail)
    with pytest.raises(RuntimeError, match="after event"):
        tick._Writer(store, False).set_status(_node(todo.id), "done", settled=True)
    row = read.one(content, todo.id)
    assert row is not None and row.tags == ["STATUS:open"]
    assert not any(change.event == "status:done" for change in content.history(todo.id))


def test_core_ask_has_text_state_tree_and_links(store: Store, content: Content) -> None:
    parent = content.put("todo", title="parent", tags=["plan-root"])
    with store.pool.connection() as connection, connection.transaction():
        ask = write.mint_ask(
            read.reader(connection),
            title="decision",
            text="Choose a route.",
            parent_id=parent.id,
            meta={"ask": {"kind": "choice"}, "dispatch": {"ready": True}},
            tags=["STATUS:open", "ask-user", f"plan:{parent.id}"],
            links=[("related-to", parent.id)],
        )
    row = read.one(content, ask)
    assert row is not None
    assert row.parent == parent.id
    assert row.text == "Choose a route."
    assert set(row.tags) == {"STATUS:open", "ask-user"}
    assert row.data == {"ask": {"kind": "choice"}}
    assert row.state["factory.dispatch"] == {"ready": True}
    assert [(e.src, e.dst) for e in content.links(ask, types="related-to")] == [
        (ask, parent.id)
    ]


def test_writer_uses_one_connection_for_status_and_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = 0

    @contextmanager
    def transaction() -> Any:
        nonlocal active
        active += 1
        try:
            yield
        finally:
            active -= 1

    connection = SimpleNamespace(transaction=transaction)
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    core = Mock()
    _poison(store, monkeypatch)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", lambda conn: core)
    calls: list[str] = []

    def tag(id: int, **kwargs: Any) -> None:
        assert active > 0
        calls.append("tag")

    def event(conn: Any, **kwargs: Any) -> int:
        assert conn is connection and active > 0
        assert kwargs == {
            "record": 1,
            "actor": tick.NAME,
            "event": "status:done",
            "payload": {"subtree_settled": True},
        }
        calls.append("event")
        return 1

    core.tag.side_effect = tag
    monkeypatch.setattr(side, "event_put", event)
    writer = tick._Writer(store, False)
    writer.set_status(_node(1), "done", settled=True)
    assert calls == ["tag", "event"]
    calls.clear()
    writer.set_status(_node(1), "open")
    assert calls == ["tag"]


def test_writer_methods_never_use_old_content(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = SimpleNamespace(transaction=lambda: nullcontext())
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    _poison(store, monkeypatch)
    core = Mock(get=lambda ids, **kwargs: [SimpleNamespace(id=ids[0], type="todo")])
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", lambda conn: core)
    node = _node(1)
    writer = tick._Writer(store, False)
    writer.stamp_meta(node, {"scope": "widget", "pipeline": {"stage": "ready"}})
    core.edit.assert_called_once_with(1, data={"scope": "widget"})
    core.state.assert_called_once_with(1, "factory.pipeline", {"stage": "ready"})
    writer.add_tag(node, "hold:brief", node.created_at)
    writer.add_tags(node, ["child-failed:1", "extra"])
    writer.remove_tags(node, ["child-failed:1", "extra"])
    assert core.tag.call_args_list[-2].kwargs == {"remove": ["child-failed"]}
    writer.comment(node, "first")
    writer.comment_id(1, "second")
    assert core.put.call_args.kwargs == {
        "under": 1,
        "text": "second",
        "data": worker_comment_meta(),
    }
    assert core.put.call_args.args == ("todo_comment",)


@pytest.mark.parametrize("kind", ["todo", "gripe"])
def test_comment_id_selects_target_kind(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    connection = SimpleNamespace(transaction=lambda: nullcontext())
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    _poison(store, monkeypatch)
    core = Mock(get=lambda ids, **kwargs: [SimpleNamespace(id=1, type=kind)])
    monkeypatch.setattr(read, "on_core", lambda target: target == kind)
    monkeypatch.setattr(read, "reader", lambda conn: core)
    tick._Writer(store, False).comment_id(1, "note")
    assert core.put.call_args.args == (f"{kind}_comment",)


def test_comment_id_refuses_other_target_before_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = SimpleNamespace(transaction=lambda: nullcontext())
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    _poison(store, monkeypatch)
    core = Mock(get=lambda ids, **kwargs: [SimpleNamespace(id=1, type="paper")])
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", lambda conn: core)
    with pytest.raises(RuntimeError, match="comment_id: target kind.*not on core yet"):
        tick._Writer(store, False).comment_id(1, "note")
    core.put.assert_not_called()


@pytest.mark.parametrize("legacy_todo", [True, False])
def test_gripe_only_gate_falls_back_only_for_a_legacy_todo(
    monkeypatch: pytest.MonkeyPatch, legacy_todo: bool
) -> None:
    connection = SimpleNamespace(transaction=lambda: nullcontext())
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    store.get_ref.return_value = SimpleNamespace(kind="todo") if legacy_todo else None
    store.chunks.list_chunks_for_ref.return_value = []
    core = Mock(get=lambda ids, **kwargs: [])
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "gripe")
    monkeypatch.setattr(read, "reader", lambda conn: core)
    writer = tick._Writer(store, False)
    if legacy_todo:
        writer.comment_id(1, "note")
        store.chunks.insert_chunks.assert_called_once()
    else:
        with pytest.raises(
            RuntimeError, match="comment_id: target kind.*not on core yet"
        ):
            writer.comment_id(1, "note")
        store.chunks.insert_chunks.assert_not_called()
    store.get_ref.assert_called_once_with(kind="todo", id=1)
    core.put.assert_not_called()


def test_dry_writer_preserves_in_memory_effects_without_store_access() -> None:
    store = Mock()
    writer = tick._Writer(store, True)
    node = _node(1)
    writer.set_status(node, "done", settled=True)
    writer.stamp_meta(node, {"scope": "widget"})
    writer.add_tag(node, "hold:brief", node.created_at)
    writer.add_tags(node, ["extra"])
    writer.remove_tags(node, ["extra"])
    writer.comment(node, "note")
    writer.comment_id(2, "outside")
    assert node.status == "done" and node.meta == {"scope": "widget"}
    assert node.open_tags == {"hold:brief": node.created_at}
    assert writer.dry_comments == [(1, "note"), (2, "outside")]
    assert store.mock_calls == []


def test_stamp_nulls_refuse_or_explicitly_remove() -> None:
    core = Mock()
    with pytest.raises(BadInput, match="null metadata stamps"):
        write.stamp(core, 1, {"scope": None})
    core.edit.assert_not_called()
    write.stamp(core, 1, {"scope": None, "pipeline": None}, allow_remove=True)
    core.edit.assert_called_once_with(1, data={"scope": None})
    core.state.assert_called_once_with(1, "factory.pipeline", None)


def test_tick_atomic_pins_nested_pool_checkouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.store import pool as pools

    conn = Mock(transaction=lambda: nullcontext())
    pool = Mock(spec=PrecisPool, connection=lambda: nullcontext(conn))
    store = Mock(pool=pool)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(pools, "apply_revision_context", Mock())
    assert not connection_is_pinned()
    with tick._tick_atomic(store) as outer:
        assert connection_is_pinned()
        # Exercise PrecisPool's real pinned-checkout branch. It cannot reach
        # the underlying pool because the outer transaction owns its connection.
        with PrecisPool.connection(pool) as nested:
            assert outer is nested is conn
    assert not connection_is_pinned()


def test_tick_atomic_refuses_a_pool_that_cannot_honor_pinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    with pytest.raises(RuntimeError, match="requires a PrecisPool"):
        with tick._tick_atomic(Mock(pool=object())):
            pytest.fail("must refuse before the write")


def test_core_plan_logs_never_reach_legacy_quest_chunks(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    root = env.core.put("todo", title="root")
    env.core.links.return_value = []
    old_log = Mock(side_effect=AssertionError("old quest chunks"))
    monkeypatch.setattr(tick, "log_plan_event", old_log)
    assert tick._tick_log_plan_event(env.store, root.id, "parked", root=root.id) is None
    quest = env.core.put("quest", title="quest")
    env.core.links.return_value = [SimpleNamespace(type="serves", dst=quest.id)]
    with pytest.raises(RuntimeError, match="_tick_log_plan_event: not on core yet"):
        tick._tick_log_plan_event(env.store, root.id, "parked", root=root.id)
    old_log.assert_not_called()


@pytest.fixture
def tick_core(monkeypatch: pytest.MonkeyPatch) -> Any:
    """An in-memory Content double with old writes, reads and SQL poisoned."""
    rows: dict[int, Any] = {}
    connection = SimpleNamespace(transaction=lambda: nullcontext())

    def execute(query: str, *args: Any, **kwargs: Any) -> None:
        assert query == "SELECT pg_advisory_xact_lock(%s)"

    connection.execute = execute
    pool = Mock(spec=PrecisPool, connection=lambda: nullcontext(connection))
    store = Mock(pool=pool)
    _poison(store, monkeypatch)
    now = datetime(2026, 12, 1, tzinfo=UTC)

    def put(type: str, **kwargs: Any) -> Any:
        id = len(rows) + 1
        row = SimpleNamespace(
            id=id,
            type=type,
            title=kwargs.get("title"),
            text=kwargs.get("text"),
            data=dict(kwargs.get("data") or {}),
            state={},
            parent=kwargs.get("parent"),
            root=kwargs.get("under"),
            tags=list(kwargs.get("tags", [])),
            pos=id,
            created_at=now,
            retired_at=None,
        )
        rows[id] = row
        return row

    def tag(id: int, *, add: Any = (), remove: Any = ()) -> None:
        row = rows[id]
        row.tags = [t for t in row.tags if t not in remove]
        for value in add:
            if value.startswith("STATUS:"):
                row.tags = [t for t in row.tags if not t.startswith("STATUS:")]
            if value not in row.tags:
                row.tags.append(value)

    def edit(id: int, *, data: Any = None, text: str | None = None) -> None:
        if text is not None:
            rows[id].text = text
        for key, value in (data or {}).items():
            if value is None:
                rows[id].data.pop(key, None)
            else:
                rows[id].data[key] = value

    def find(**kwargs: Any) -> list[Any]:
        return [
            row
            for row in rows.values()
            if row.type == kwargs.get("types")
            and row.root == kwargs.get("under")
            and (row.retired_at is None or kwargs.get("retired"))
        ]

    core = Mock(
        put=Mock(side_effect=put),
        tag=Mock(side_effect=tag),
        edit=Mock(side_effect=edit),
        state=Mock(
            side_effect=lambda id, key, value: rows[id].state.update({key: value})
        ),
        get=lambda ids, **kwargs: [rows[id] for id in ids if id in rows],
        find=Mock(side_effect=find),
        tags=Mock(
            side_effect=lambda ids, **kwargs: [
                SimpleNamespace(record=id, name=tag, set_at=now)
                for id in ids
                for tag in rows[id].tags
                if tag.startswith("STATUS:")
            ]
        ),
    )
    event = Mock(return_value=1)
    monkeypatch.setattr(read, "on_core", lambda kind: kind in {"todo", "gripe"})
    monkeypatch.setattr(read, "reader", lambda conn: core)
    monkeypatch.setattr(side, "event_put", event)
    return SimpleNamespace(
        store=store, core=core, rows=rows, connection=connection, event=event, now=now
    )


@pytest.mark.parametrize("mint", ["brief", "stamp", "orphan", "rerun", "unplaced"])
def test_ask_mints_never_use_old_content(tick_core: Any, mint: str) -> None:
    env = tick_core
    root = env.core.put("todo", title="root")
    task = env.core.put("todo", title="task", parent=root.id)
    node = _node(task.id)
    node.root = root.id
    ask: int | None
    if mint == "brief":
        ask = tick._mint_brief_ask(env.store, node, 3, "chain")
    elif mint == "stamp":
        ask = tick._mint_stamp_ask(env.store, node, 3, "abc1234", "WriteError")
    elif mint == "orphan":
        ask = tick._mint_orphan_ask(env.store, node, 60)
    elif mint == "rerun":
        ask = tick._mint_rerun_ask(env.store, node, "WriteError", "Still waiting.")
    else:
        job = _node(3)
        job.kind = "job"
        ask = tick._mint_unplaced_ask(
            env.store, node, job, 60, "missing capability", held_host=None
        )
    assert ask is not None
    row = env.rows[ask]
    assert row.parent == root.id and row.text
    assert set(row.tags) == (
        {"STATUS:open", "ask-user"}
        if mint == "unplaced"
        else {"STATUS:open", "ask-user", "showstopper"}
    )
    assert "ask" in row.data
    if mint in {"stamp", "orphan"}:
        env.core.link.assert_called_once_with(
            root.id if mint == "stamp" else node.id, "blocked-by", ask
        )
    else:
        env.core.link.assert_not_called()


@pytest.mark.parametrize("block_root", [False, True])
def test_coordinator_ask_placement_and_blocker(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch, block_root: bool
) -> None:
    env = tick_core
    root = env.core.put("todo", title="root")
    node = _node(root.id)
    plan = tick._Plan([root.id], {node.id: node}, {})
    monkeypatch.setattr(tick, "_release_hold", lambda *args: None)
    ask = tick._mint_coordinator_ask(
        env.store,
        plan,
        node,
        title="decision",
        body="Choose a route.",
        context="The task needs a ruling.",
        now=env.now,
        block_node=block_root,
        extra_meta={"dispatch": {"ready": True}},
    )
    assert env.rows[ask].parent == (None if block_root else root.id)
    assert env.rows[ask].state == {"factory.dispatch": {"ready": True}}
    assert set(env.rows[ask].tags) == {
        "STATUS:open",
        "ask-user",
        "showstopper",
        tick.COORDINATOR_ASK_TAG,
    }
    assert ask in plan.nodes
    if block_root:
        env.core.link.assert_called_once_with(root.id, "blocked-by", ask)
        assert plan.blockers[root.id][0].id == ask
    else:
        env.core.link.assert_not_called()
        assert ask in node.children


@pytest.mark.parametrize(
    ("status", "spec", "retired", "skip"),
    [
        ("open", {"kind": "answer"}, False, None),
        ("done", {"kind": "answer"}, False, "terminal"),
        ("paused", {"kind": "answer"}, False, "paused"),
        ("open", {"kind": "other"}, False, "spec-changed"),
        ("open", {"kind": "answer"}, True, "retired"),
    ],
)
def test_gate_recheck_reads_and_locks_core(
    tick_core: Any,
    status: str,
    spec: dict[str, Any],
    retired: bool,
    skip: str | None,
) -> None:
    env = tick_core
    row = env.core.put("todo", data={"gate": spec}, tags=[f"STATUS:{status}"])
    if retired:
        row.retired_at = env.now
    result = tick._gate_write_recheck(
        env.store, env.connection, row.id, {"kind": "answer"}
    )
    assert result[0] == skip
    if retired:
        env.core.lock.assert_not_called()
    else:
        env.core.lock.assert_called_once_with([row.id], wait=True)


def test_gate_stamp_and_close_never_use_old_tables(tick_core: Any) -> None:
    env = tick_core
    spec = {"kind": "answer"}
    row = env.core.put("todo", data={"gate": spec}, tags=["STATUS:open"])
    node = _node(row.id)
    node.meta = {"gate": spec}
    plan = tick._Plan([node.id], {node.id: node}, {})
    result = tick.PassResult(dry_run=False)
    verdict = {"open": True, "why": "answered"}
    assert tick._stamp_gate_result(env.store, node, verdict, True, result)
    assert row.data["gate_result"] == verdict
    assert tick._close_gate(env.store, plan, node, verdict, True, result)
    assert node.status == "done" and row.tags == ["STATUS:done"]
    env.event.assert_called_once_with(
        env.connection,
        record=node.id,
        actor=tick.NAME,
        event="status:done",
        payload=None,
    )
    env.event.reset_mock()
    # A second close observes the live terminal status and writes nothing.
    assert not tick._close_gate(env.store, plan, node, verdict, True, result)
    env.event.assert_not_called()


def test_guarded_node_close_and_gate_reset_never_use_old_tables(tick_core: Any) -> None:
    env = tick_core
    spec = {"kind": "sha-in-prod", "args": {"sha": "abc1234"}}
    row = env.core.put("todo", data={"gate": spec}, tags=["STATUS:open"])
    node = _node(row.id)
    node.meta = {"gate": spec}
    writer = tick._Writer(env.store, False)
    result = tick.PassResult(dry_run=False)
    assert tick._close_node_status(env.store, writer, node, "done", "closed", result)
    assert row.tags == ["STATUS:done"]
    assert env.core.put.call_args.args == ("todo_comment",)
    plan = tick._Plan([node.id], {node.id: node}, {})
    tick._reset_gates(plan, writer, result, node, ["abc1234"])
    assert row.tags == ["STATUS:open"]
    assert row.data["gate"]["args"]["sha"] == tick._templates.PENDING_SHA
    assert "gate_result" not in row.data


def test_gripe_note_and_cooldown_are_gripe_gated(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers import gripe_dispatch

    env = tick_core
    todo = env.core.put("todo", title="task")
    gripe = env.core.put("gripe", title="problem")
    node = _node(todo.id)
    env.core.put("todo_comment", under=todo.id, text="moot: already handled")
    assert tick._gripe_verdict_note(env.store, gripe.id, node, "moot: already handled")
    assert env.core.put.call_args.args == ("gripe_comment",)
    assert "plan dropped" in env.core.put.call_args.kwargs["text"]
    assert tick._gripe_verdict_note(env.store, gripe.id, node, None) is None
    monkeypatch.setattr(gripe_dispatch, "moot_cooldown_hours", lambda store: 2)
    # A gripe write must keep working when todo writes are off core.
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "gripe")
    until = tick._cool_moot_gripe(env.store, gripe.id)
    assert until and until.endswith("Z")
    assert gripe.data[gripe_dispatch.DISPATCH_COOLDOWN_META] == until


def test_verified_moot_resolves_the_gripe_and_skips_the_alert_on_core(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.plans.nodes import MOOT_TAG
    from precis.workers.job_types import land_slice

    env = tick_core
    row = env.core.put("todo", title="triage", tags=["STATUS:done", MOOT_TAG])
    node = _node(row.id)
    node.status = "done"
    node.meta = {"generate": {"role": "triage", "from": "gr9"}}
    node.open_tags[MOOT_TAG] = env.now
    plan = tick._Plan([node.id], {node.id: node}, {})
    sha = "f628e681f"
    monkeypatch.setattr(
        plan,
        "jobs",
        lambda n: [
            SimpleNamespace(meta={tick.MOOT_VERIFIED_KEY: {"sha": sha, "line": "x"}})
        ],
    )
    monkeypatch.setattr(tick, "_plan_gripe", lambda store, root: 9)
    notified: list[tuple[int, str]] = []

    def notify(store: Any, gid: int, s: str, subject: str, todo: int) -> str:
        notified.append((gid, s))
        return "stamped"

    monkeypatch.setattr(land_slice, "_notify_gripe", notify)
    monkeypatch.setattr(
        tick, "raise_alert", Mock(side_effect=AssertionError("alert on core"))
    )
    result = tick.PassResult(dry_run=False)
    tick._step_moot(env.store, plan, tick._Writer(env.store, False), result)
    assert notified == [(9, sha)]
    assert "stamped" in result.notes
    assert any("moot alert: not on core yet, skipped" in n for n in result.notes)
    assert MOOT_TAG not in row.tags


def test_hold_and_deploy_log_never_use_old_content(tick_core: Any) -> None:
    env = tick_core
    row = env.core.put("todo", title="task")
    node = _node(row.id)
    writer = tick._Writer(env.store, False)
    tick._write_hold(writer, node, {"why": "waiting"})
    assert row.data[tick.DISPATCH_HOLD_KEY] == {"why": "waiting"}
    tick._write_hold(writer, node, None)
    assert tick.DISPATCH_HOLD_KEY not in row.data
    result = tick.PassResult(dry_run=False)
    tick._log_deploy_refusal(writer, result, node, "waiting for approval")
    assert row.data[tick.DEPLOY_REFUSAL_LOGGED_KEY] == "waiting for approval"
    assert (
        env.core.put.call_args.kwargs["text"] == "plan_dispatch: waiting for approval"
    )
    writes = env.core.put.call_count
    tick._log_deploy_refusal(writer, result, node, "waiting for approval")
    assert env.core.put.call_count == writes
    tick._log_deploy_refusal(writer, result, node, None)
    assert tick.DEPLOY_REFUSAL_LOGGED_KEY not in row.data


def test_host_gap_close_and_review_links_never_use_old_tables(tick_core: Any) -> None:
    env = tick_core
    row = env.core.put("todo", title="ask", tags=["STATUS:open"])
    writer = tick._Writer(env.store, False)
    result = tick.PassResult(dry_run=False)
    tick._close_host_gap_ask(writer, result, row.id, {}, "done", "capability restored")
    assert row.tags == ["STATUS:done"]
    assert row.data[tick.HOST_GAP_ASK_KEY] == {
        "closed_by": "tick",
        "closed_why": "capability restored",
    }
    # This direct close never wrote the accounting event on the old side.
    env.event.assert_not_called()
    tick._link_reviews(writer, row.id, [2, 3])
    assert [call.args for call in env.core.link.call_args_list] == [
        (row.id, "related-to", 2),
        (row.id, "related-to", 3),
    ]


def test_release_gate_links_never_use_old_tables(tick_core: Any) -> None:
    env = tick_core
    release = _node(1)
    release.meta = {"op": "repo_release"}
    reviewer = _node(2)
    reviewer.root = release.id
    gate = _node(3)
    gate.root = release.id
    plan = tick._Plan(
        [release.id],
        {n.id: n for n in (release, reviewer, gate)},
        {release.id: [tick._Blocker(reviewer.id, "open", False, env.now)]},
    )
    tick._gate_release_on(
        env.store, plan, tick._Writer(env.store, False), reviewer, gate.id, env.now
    )
    env.core.link.assert_called_once_with(release.id, "blocked-by", gate.id)


def test_pass_wide_steps_with_nothing_to_do_do_not_refuse_on_core(
    tick_core: Any,
) -> None:
    env = tick_core
    node = _node(1)
    writer = tick._Writer(env.store, False)
    result = tick.PassResult(dry_run=False)
    # No displaced reviewer: the unported failover must not stop the pass.
    tick._step_review_lane_failover(
        tick._Plan([node.id], {node.id: node}, {}), writer, result, (), env.now
    )
    # Gripe is live on core: the unported lease sweep skips and says so.
    tick._step_gripe_leases(env.store, writer, result, env.now)
    assert result.notes == ["gripe leases: not on core yet, sweep skipped"]
    env.core.put.assert_not_called()
    env.core.tag.assert_not_called()


def test_scoped_pass_loads_only_its_roots_and_skips_global_sweeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded: list[Any] = []

    @contextmanager
    def lock(*args: Any, **kwargs: Any) -> Any:
        yield True

    def load(store: Any, roots: list[int] | None = None) -> tick._Plan:
        loaded.append(roots)
        return tick._Plan([], {}, {})

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a sweep outside the loaded plans ran")

    monkeypatch.setattr(tick, "try_xact_advisory_lock", lock)
    monkeypatch.setattr(tick, "_load", load)
    monkeypatch.setattr(tick._lanes, "load_lanes", lambda store: ())
    monkeypatch.setattr(tick, "_spend_rules", lambda store: {})
    for sweep in ("_restore_settled_dead_chains", "_step_dead_roots"):
        monkeypatch.setattr(tick, sweep, refuse)
    monkeypatch.setattr(tick, "_stale_gripe_claims", refuse)
    steps = [
        name
        for name in dir(tick)
        if name.startswith("_step_")
        and name not in ("_step_dead_roots", "_step_hygiene", "_step_gripe_leases")
    ]
    for name in steps:
        monkeypatch.setattr(tick, name, lambda *a, **kw: None)
    monkeypatch.setattr(tick, "_release_test_holds", lambda plan, w, res: plan)
    res = tick.run_pass(SimpleNamespace(dsn="unused"), roots=[7])
    assert loaded == [[7]]
    assert res.scoped
    assert res.notes[0].startswith("scoped to roots 7:")


def test_tick_job_refuses_its_roots_param(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job's roots param is not a scoped pass on the new layout: the job
    runs no pass at all and ends refused (gr8889465, gr8889497)."""
    seen: list[dict[str, Any]] = []

    def run_pass(store: Any, **kwargs: Any) -> tick.PassResult:
        seen.append(kwargs)
        return tick.PassResult(dry_run=False)

    monkeypatch.setattr(tick, "run_pass", run_pass)
    monkeypatch.setattr(tick, "read_only_reason", lambda store, params: None)
    ctx = Mock()
    ctx.meta = {"params": {"roots": [7, 8]}}
    tick._dispatch(ctx, tick.SPEC)
    assert seen == []
    ctx.record_failure.assert_called_once_with(
        "scoped plan passes are not on the new layout yet", failure_class="input"
    )


@pytest.mark.parametrize("site", ["dead-close", "dead-reopen", "gripe", "claims"])
def test_unported_writes_refuse_before_old_access(tick_core: Any, site: str) -> None:
    env = tick_core
    node = _node(1)
    writer = tick._Writer(env.store, False)
    result = tick.PassResult(dry_run=False)
    with pytest.raises(RuntimeError, match="not on core yet"):
        if site == "dead-close":
            tick._close_dead_chain_node(writer, node, "closed", result)
        elif site == "dead-reopen":
            tick._reopen_dead_closed(writer, node, env.now, "reopened")
        elif site == "gripe":
            tick._release_gripe(env.store, 1, env.now)
        else:
            tick._stale_gripe_claims(env.connection, env.now)
    env.core.put.assert_not_called()
    env.core.tag.assert_not_called()


def test_park_stamp_updates_core_ask_text_once(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    task = env.core.put("todo", title="task")
    ask = env.core.put("todo", title="ask", text="A decision is needed.")
    node = _node(task.id)
    plan = tick._Plan(
        [node.id],
        {node.id: node},
        {node.id: [tick._Blocker(ask.id, "open", True, env.now)]},
    )
    parked = {"sha": "abc1234", "head": "def5678", "host": "", "ref": "work"}
    monkeypatch.setattr(tick, "_is_parked", lambda *args: True)
    monkeypatch.setattr(tick, "_park_source", lambda *args: (parked, "saved"))
    monkeypatch.setattr(tick, "_park_comment", lambda *args: "Work saved.")
    line = tick._slice_park.BODY_MARK + " saved work"
    monkeypatch.setattr(tick, "_park_line", lambda *args: line)
    monkeypatch.setattr(tick, "_park_newer_line", lambda *args: None)
    result = tick.PassResult(dry_run=False)
    writer = tick._Writer(env.store, False)
    tick._step_park_stamp(plan, writer, result)
    assert task.data[tick._slice_park.PARKED_KEY] == parked
    assert ask.text == "A decision is needed.\n\n" + line
    writes = env.core.edit.call_count
    tick._step_park_stamp(plan, writer, result)
    assert env.core.edit.call_count == writes


def test_host_gap_ask_reader_uses_core_status_set_time(tick_core: Any) -> None:
    from datetime import timedelta

    env = tick_core
    rec = {"host": "", "token": "capability", "reviews": [3]}
    opened = env.core.put(
        "todo", data={tick.HOST_GAP_ASK_KEY: rec}, tags=["STATUS:open"]
    )
    closed = env.core.put(
        "todo", data={tick.HOST_GAP_ASK_KEY: rec}, tags=["STATUS:done"]
    )
    env.core.put("todo", data={}, tags=["STATUS:open"])
    assert tick._host_gap_asks(env.store) == [(opened.id, rec, None)]
    assert tick._host_gap_asks(
        env.store, closed_since=env.now - timedelta(seconds=1)
    ) == [(closed.id, rec, env.now)]
    assert tick._host_gap_asks(env.store, closed_since=env.now) == []
    env.core.tags.assert_called_with([closed.id], namespaces="STATUS")


def test_host_gap_ask_mint_and_refresh_never_use_old_content(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.executors import _common

    env = tick_core
    review = env.core.put("todo", title="review")
    next_review = env.core.put("todo", title="another review")
    node = _node(review.id)
    plan = tick._Plan([node.id], {node.id: node}, {})
    result = tick.PassResult(dry_run=False)
    result.host_gaps[("", "capability")] = [review.id]
    monkeypatch.setattr(_common, "advertised_by_host", lambda conn: {})
    writer = tick._Writer(env.store, False)
    tick._step_host_gap_asks(plan, writer, result, env.now)
    asks = [r for r in env.rows.values() if tick.HOST_GAP_ASK_KEY in r.data]
    assert len(asks) == 1
    ask = asks[0]
    assert ask.parent is None and set(ask.tags) == {"STATUS:open", "ask-user"}
    assert ask.text and ask.data[tick.HOST_GAP_ASK_KEY]["reviews"] == [review.id]
    env.core.link.assert_called_once_with(ask.id, "related-to", review.id)
    result.host_gaps[("", "capability")] = [next_review.id, review.id]
    tick._step_host_gap_asks(plan, writer, result, env.now)
    assert ask.data[tick.HOST_GAP_ASK_KEY]["reviews"] == [review.id, next_review.id]
    assert len([r for r in env.rows.values() if tick.HOST_GAP_ASK_KEY in r.data]) == 1
    assert env.core.link.call_args.args == (ask.id, "related-to", next_review.id)


def test_pin_image_outside_ask_close_uses_core_without_done_event(
    tick_core: Any,
) -> None:
    env = tick_core
    task = env.core.put("todo", title="pin", tags=["STATUS:done"])
    ask = env.core.put("todo", title="image ask", tags=["STATUS:open"])
    node = _node(task.id)
    node.status = "done"
    node.meta = {"op": tick.PIN_BUMP_OP, tick.PIN_IMAGE_ASK_KEY: {"ask": ask.id}}
    plan = tick._Plan([node.id], {node.id: node}, {})
    tick._step_pin_image_ask(
        plan, tick._Writer(env.store, False), tick.PassResult(dry_run=False), env.now
    )
    assert ask.tags == ["STATUS:done"]
    env.event.assert_not_called()
    assert tick.PIN_IMAGE_ASK_KEY not in task.data
    assert env.core.put.call_args.args == ("todo_comment",)
    assert env.core.put.call_args.kwargs["under"] == ask.id


@pytest.mark.parametrize("has_target", [False, True])
def test_review_revert_adds_core_blocker_links(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch, has_target: bool
) -> None:
    env = tick_core
    reviewer_row = env.core.put("todo", title="reviewer")
    target_row = env.core.put("todo", title="target", tags=["STATUS:done"])
    reviewer, target = _node(reviewer_row.id), _node(target_row.id)
    target.root = reviewer.root
    target.status = "done"
    plan = tick._Plan([reviewer.id], {n.id: n for n in (reviewer, target)}, {})
    monkeypatch.setattr(
        tick, "_review_targets", lambda *args: [target] if has_target else []
    )
    monkeypatch.setattr(tick, "_landed_sha", lambda *args: "abc1234")
    monkeypatch.setattr(tick, "_second_repo", lambda *args: None)
    monkeypatch.setattr(tick, "_release_scope_target", lambda *args: None)
    monkeypatch.setattr(tick, "_tag_minted_repo", lambda *args: None)
    monkeypatch.setattr(tick, "_gate_release_on", lambda *args: None)
    monkeypatch.setattr(tick, "_reset_gates", lambda *args: None)

    def mint(*args: Any) -> int:
        row = env.core.put("todo", title="revert")
        minted = _node(row.id)
        minted.root = reviewer.root
        plan.nodes[row.id] = minted
        return int(row.id)

    monkeypatch.setattr(tick, "_mint_task", mint)
    revert = tick._review_revert(
        env.store,
        plan,
        tick._Writer(env.store, False),
        tick.PassResult(dry_run=False),
        reviewer,
        "target",
        "The change needs reversal.",
        env.now,
    )
    blocked = target if has_target else reviewer
    env.core.link.assert_called_once_with(blocked.id, "blocked-by", revert)
    assert plan.blockers[blocked.id][-1].id == revert
    if has_target:
        assert target_row.tags == ["STATUS:open"]


def test_repeat_preland_stop_reuses_ask_and_core_link(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    rows = [env.core.put("todo", title=title) for title in ("reviewer", "task", "ask")]
    reviewer, task, ask = [_node(row.id) for row in rows]
    ask.meta = {tick.PRELAND_STOP_KEY: {"repeats": 1}}
    plan = tick._Plan([reviewer.id], {n.id: n for n in (reviewer, task, ask)}, {})
    monkeypatch.setattr(tick, "_open_preland_stop_ask", lambda *args: ask)
    tick._park_preland_rounds(
        plan,
        tick._Writer(env.store, False),
        tick.PassResult(dry_run=False),
        reviewer,
        task,
        "FIX",
        "finding",
        ("same finding", "The finding was not addressed."),
        env.now,
        pushed="abc1234",
    )
    env.core.link.assert_called_once_with(task.id, "blocked-by", ask.id)
    assert rows[-1].data[tick.PRELAND_STOP_KEY]["repeats"] == 2
    assert plan.blockers[task.id][0].id == ask.id
    assert [r.type for r in env.rows.values()].count("todo") == 3


def test_brief_close_core_claim_status_receipt_and_post_refusal(tick_core: Any) -> None:
    env = tick_core
    row = env.core.put("todo", title="brief", tags=["STATUS:open", "claimed-by:holder"])
    node = _node(row.id)
    node.open_tags["claimed-by:holder"] = env.now
    writer = tick._Writer(env.store, False)
    record = {"revision": "abc1234"}
    brief = tick.Brief(node.id, "Build it.", (node.id, "abc1234"))
    with pytest.raises(RuntimeError, match="_close_brief_node: not on core yet"):
        tick._close_brief_node(
            env.store, writer, node, record, [], post=(node, node.id, brief)
        )
    env.core.tag.assert_not_called()
    tick._close_brief_node(
        env.store, writer, node, record, ["claimed-by:holder"], post=None
    )
    assert row.tags == ["STATUS:done"] and node.status == "done"
    assert row.data[tick._BRIEF_READ_KEY] == record
    assert not node.open_tags
    env.event.assert_called_once_with(
        env.connection,
        record=row.id,
        actor=tick.NAME,
        event="status:done",
        payload=None,
    )


def test_source_chain_gate_refuses_before_writing(tick_core: Any) -> None:
    env = tick_core
    root = _node(1)
    root.meta[tick.SOURCE_TODO_KEY] = 3
    gate = _node(2)
    gate.root = root.id
    gate.parent_id = root.id
    gate.meta["gate"] = {"kind": "sha-in-prod", "args": {"sha": "abc1234"}}
    plan = tick._Plan([root.id], {root.id: root, gate.id: gate}, {})
    with pytest.raises(RuntimeError, match="_close_gate: not on core yet"):
        tick._close_gate(
            env.store, plan, gate, {"open": True}, True, tick.PassResult(dry_run=False)
        )
    env.core.tag.assert_not_called()
    env.core.edit.assert_not_called()


def test_release_fix_loop_refuses_before_old_access(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    node = _node(1)
    node.meta["loop"] = {"body": "release-fix", "count": 0, "until": {}}
    plan = tick._Plan([node.id], {node.id: node}, {})
    monkeypatch.setattr(
        tick._gates,
        "evaluate",
        lambda *args, **kwargs: SimpleNamespace(open=False, why="red"),
    )
    with pytest.raises(RuntimeError, match="_step_loops: not on core yet"):
        tick._step_loops(
            env.store,
            plan,
            tick._Writer(env.store, False),
            tick.PassResult(dry_run=False),
            env.now,
        )
    env.core.tag.assert_not_called()
    env.core.edit.assert_not_called()


def test_core_gripe_run_close_ends_a_chain_on_core(
    store: Store, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers import core_gripe_run as kit

    root = content.put("todo", title="Fix gr1", tags=["STATUS:open"])
    build = content.put("todo", title="build", parent=root.id, tags=["STATUS:open"])
    done = content.put("todo", title="old", parent=root.id, tags=["STATUS:done"])
    gate = content.put("todo", title="gate", parent=build.id, tags=["STATUS:blocked"])
    monkeypatch.setattr(kit, "live_runs", lambda s, ids: [])

    plan = kit.close(store, root.id, "superseded", dry_run=True)
    assert sorted(plan[:-1]) == sorted(
        [f"td{build.id} open -> won't-do", f"td{gate.id} blocked -> won't-do"]
    )
    assert plan[-1] == f"td{root.id} open -> won't-do"
    untouched = read.one(content, build.id)
    assert untouched is not None and untouched.tags == ["STATUS:open"]

    kit.close(store, root.id, "superseded", dry_run=False)
    for row in (root, build, gate):
        got = read.one(content, row.id)
        assert got is not None and "STATUS:won't-do" in got.tags
    old = read.one(content, done.id)
    assert old is not None and "STATUS:done" in old.tags
    texts = [r.text for r in comments.pieces(content, root.id, "todo_comment")]
    assert texts == ["core-gripe-run close: superseded"]
    assert kit.close(store, root.id, "again", dry_run=False) == []
    with pytest.raises(SystemExit, match="not a live todo root"):
        kit.close(store, build.id, "child", dry_run=True)
