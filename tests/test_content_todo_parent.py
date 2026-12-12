"""todo/put parent_id: a structural parent, judged as a comment's root is.

The parent must be a live todo the caller may write; every refusal answers
exactly as an absent id. The child is stored with Content's structural
parent, which tree scopes and plan walks read (S3a of the d2 scope).
"""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

import precis.content as api
from precis.content import gate
from precis.content.handler import ConnectionSource
from precis.content.kinds.gripe import GripeHandler
from precis.content.kinds.todo import TodoHandler
from precis.errors import BadInput, Denied, Gone, NotFound
from precis.mcpd._inventory import argument_set
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import plan, read
from precis.workers.job_types import plan_dispatch as tick

pytestmark = pytest.mark.db


def _refuse_placement(
    who: gate.Principal, content: Content, write: gate.Write, door: gate.Door
) -> None:
    if write.verb == "place":
        raise Denied("this caller may not write under that todo", next="ask")


def _invariant_on_placement(
    who: gate.Principal, content: Content, write: gate.Write, door: gate.Door
) -> None:
    if write.verb == "place":
        raise BadInput("this todo takes no more children", next="close one first")


@pytest.fixture
def pool(
    content_db: psycopg.Connection[Any],
    content: Content,
    monkeypatch: pytest.MonkeyPatch,
) -> ConnectionSource:
    types = registry_rows(content_db)
    for type, code in (
        ("todo", "td"),
        ("todo_comment", "z2"),
        ("gripe", "gr"),
        ("gripe_comment", "z3"),
    ):
        if type not in types:
            register_type(content_db, type=type, code=code)
    monkeypatch.setattr(api, "bind", lambda connection, **kw: content)
    return cast(
        ConnectionSource, SimpleNamespace(connection=lambda: nullcontext(content_db))
    )


@pytest.fixture
def handler(pool: ConnectionSource) -> TodoHandler:
    return TodoHandler(pool, actor=ACTOR)


def _todos(content: Content) -> int:
    found = content.find(types="todo", count=True)
    assert isinstance(found, int)
    return found


def test_put_declares_parent_id_for_todo_only() -> None:
    assert TodoHandler.placeable and not GripeHandler.placeable
    assert "parent_id" in argument_set(TodoHandler, "put")
    assert "parent_id" not in argument_set(GripeHandler, "put")


def test_an_allowed_parent_is_the_structural_parent(
    handler: TodoHandler, content: Content
) -> None:
    parent = content.put("todo", text="Programme", tags=["STATUS:open"])
    response = handler.put(text="Child step", parent_id=parent.handle)
    assert response.ref_id is not None
    # The reply names where the record went (the ack is the effect).
    assert f" under {parent.handle} — " in response.body
    child = content.get(response.ref_id)[0]
    assert child.type == "todo" and child.parent == parent.id
    assert child.root is None and child.tags == ["STATUS:open"]
    # A number names the same parent.
    second = handler.put(text="Second step", parent_id=parent.id)
    assert second.ref_id is not None
    assert content.get(second.ref_id)[0].parent == parent.id
    # Structural, not a graph edge.
    assert content.links(child.id) == []


def test_tree_and_plan_reads_reach_the_child(
    handler: TodoHandler, content: Content
) -> None:
    root = content.put("todo", text="Plan root", tags=["STATUS:open"])
    middle_id = handler.put(text="Strand", parent_id=root.id).ref_id
    assert middle_id is not None
    leaf_id = handler.put(text="Leaf task", parent_id=middle_id).ref_id
    assert leaf_id is not None
    middle, leaf = content.get([middle_id, leaf_id], follow=False)
    # Plan walks read direct children by parent (todocore.links, tick).
    children = content.find(types="todo", parent=root.id)
    assert isinstance(children, list)
    assert [row.id for row in children] == [middle.id]
    # The plan tree walks: the tick's subtree and the descendant sweep.
    assert {(row.id, depth) for row, depth in plan.subtree(content, root.id)} == {
        (root.id, 0),
        (middle.id, 1),
        (leaf.id, 2),
    }
    assert {
        (id, top)
        for id, top, _ in plan.descendants_with_root_status(content, [root.id])
    } == {(middle.id, root.id), (leaf.id, root.id)}
    # The door's search by direct parent.
    direct = handler.search(parent=middle.handle, limit=10).body
    assert leaf.handle in direct and root.handle not in direct


def _refused(handler: TodoHandler, content: Content, parent_id: int | str) -> NotFound:
    before = _todos(content)
    with pytest.raises(NotFound) as caught:
        handler.put(text="Orphan", parent_id=parent_id)
    assert _todos(content) == before, "a refused placement creates nothing"
    return caught.value


def test_an_absent_parent_answers_absent(
    handler: TodoHandler, content: Content
) -> None:
    error = _refused(handler, content, 987654321)
    assert error.cause == "parent_id 987654321 is absent"


def test_a_parent_of_another_kind_answers_as_absent(
    handler: TodoHandler, content: Content
) -> None:
    gripe = content.put("gripe", text="Not a todo", tags=["STATUS:open"])
    error = _refused(handler, content, gripe.id)
    assert error.cause == f"parent_id {gripe.id} is absent"
    assert "gripe" not in str(error)


def test_a_comment_is_no_parent(handler: TodoHandler, content: Content) -> None:
    task = content.put("todo", text="Task", tags=["STATUS:open"])
    piece = content.put("todo_comment", under=task.id, text="A note")
    error = _refused(handler, content, piece.id)
    assert error.cause == f"parent_id {piece.id} is absent"


def test_a_retired_parent_the_caller_may_read_answers_gone(
    handler: TodoHandler, content: Content
) -> None:
    parent = content.put("todo", text="Old plan", tags=["STATUS:open"])
    content.retire(parent.id)
    before = _todos(content)
    with pytest.raises(Gone) as caught:
        handler.put(text="Orphan", parent_id=parent.id)
    assert caught.value.cause == f"parent_id {parent.handle} is retired"
    assert _todos(content) == before


def test_a_retired_parent_the_caller_may_not_read_answers_as_absent(
    handler: TodoHandler, content: Content
) -> None:
    parent = content.put("todo", text="Old plan", tags=["STATUS:open"])
    content.retire(parent.id)
    with gate.credential(lambda kind, id: id != parent.id):
        error = _refused(handler, content, parent.id)
    assert error.cause == f"parent_id {parent.id} is absent"


def test_search_parent_lists_a_placed_child_and_under_does_not(
    handler: TodoHandler, content: Content
) -> None:
    parent = content.put("todo", text="Programme", tags=["STATUS:open"])
    child_id = handler.put(text="Placed child", parent_id=parent.id).ref_id
    assert child_id is not None
    child = content.get(child_id)[0]
    assert child.handle in handler.search(parent=parent.handle, limit=10).body
    # gr8889040: under= selects body pieces by root, not structural
    # descendants. When under= is fixed to walk the tree, this flips.
    assert child.handle not in handler.search(under=parent.handle, limit=10).body


def test_a_parent_the_credential_does_not_admit_answers_as_absent(
    handler: TodoHandler, content: Content
) -> None:
    parent = content.put("todo", text="Someone else's plan", tags=["STATUS:open"])
    with gate.credential(lambda kind, id: id != parent.id):
        error = _refused(handler, content, parent.id)
    assert error.cause == f"parent_id {parent.id} is absent"
    with gate.credential(lambda kind, id: kind == "todo"):
        assert handler.put(text="Allowed", parent_id=parent.id).ref_id is not None


def test_a_parent_the_write_gate_refuses_answers_as_absent(
    pool: ConnectionSource, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A todo door whose write gate refuses every placement.
    guarded = TodoHandler(pool, actor=ACTOR)
    rules: tuple[gate.TagRule, ...] = (*TodoHandler.tag_rules, _refuse_placement)
    monkeypatch.setattr(guarded, "tag_rules", rules)
    parent = content.put("todo", text="Guarded plan", tags=["STATUS:open"])
    error = _refused(guarded, content, parent.id)
    assert error.cause == f"parent_id {parent.id} is absent"
    assert "may not write" not in str(error) and error.__cause__ is None
    # The same door still creates a todo with no parent.
    assert guarded.put(text="Unplaced").ref_id is not None


def test_a_comment_takes_no_parent_id(handler: TodoHandler, content: Content) -> None:
    task = content.put("todo", text="Task", tags=["STATUS:open"])
    other = content.put("todo", text="Other", tags=["STATUS:open"])
    with pytest.raises(BadInput, match="parent_id"):
        handler.put(id=task.id, text="note", parent_id=other.id)
    assert content.find(types="todo_comment", under=task.id) == []


def test_parent_id_takes_one_handle(handler: TodoHandler, content: Content) -> None:
    parent = content.put("todo", text="Plan", tags=["STATUS:open"])
    with pytest.raises(BadInput, match="parent_id requires one"):
        handler.put(text="Child", parent_id=[parent.id])


def test_a_kind_that_is_not_placeable_keeps_refusing_parent_id(
    pool: ConnectionSource, content: Content
) -> None:
    gripes = GripeHandler(pool, actor=ACTOR)
    parent = content.put("gripe", text="Issue", tags=["STATUS:open"])
    with pytest.raises(BadInput, match="parent_id"):
        gripes.put(text="Child issue", parent_id=parent.id)


def test_a_run_that_may_not_write_is_refused_before_any_lock(
    handler: TodoHandler, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only principal (PRECIS_MCP_READ_ONLY, agent_ro, a read-only
    transaction, with no denied-verb list) is refused as its put is, and the
    parent is never locked: a lock is a write a read-only run cannot take."""
    parent = content.put("todo", text="Plan", tags=["STATUS:open"])
    monkeypatch.setattr(handler, "_principal", lambda: gate.Principal(read_only=True))
    locked: list[object] = []
    taking = content.lock

    def lock(ids: Any, **kw: Any) -> Any:
        locked.append(ids)
        return taking(ids, **kw)

    monkeypatch.setattr(content, "lock", lock)
    before = _todos(content)
    with pytest.raises(Denied):
        handler.put(text="Child", parent_id=parent.id)
    assert locked == [], "a read-only run took a lock on the parent"
    assert _todos(content) == before


def _chain(content: Content, levels: int) -> list[int]:
    """A root and ``levels`` todos under it, one per depth: ids by depth."""
    ids = [content.put("todo", text="Depth 0", tags=["STATUS:open"]).id]
    for depth in range(1, levels + 1):
        ids.append(
            content.put(
                "todo", text=f"Depth {depth}", tags=["STATUS:open"], parent=ids[-1]
            ).id
        )
    return ids


def test_a_parent_at_depth_eight_takes_a_child(
    handler: TodoHandler, content: Content
) -> None:
    ids = _chain(content, 8)
    child = handler.put(text="Depth 9", parent_id=ids[8]).ref_id
    assert child is not None
    assert content.get(child)[0].parent == ids[8]


def test_a_parent_at_depth_nine_takes_no_child(
    handler: TodoHandler, content: Content
) -> None:
    """The legacy MAX_DEPTH=10 guard (check_depth_under): the library's
    placement check has no depth, so the door keeps it."""
    ids = _chain(content, 9)
    before = _todos(content)
    with pytest.raises(BadInput) as caught:
        handler.put(text="Depth 10", parent_id=ids[9])
    parent = content.get(ids[9])[0]
    assert caught.value.cause == (
        f"depth limit hit (parent_id {parent.handle} is at depth 9, max is 10)"
    )
    assert _todos(content) == before, "a refused placement creates nothing"


def test_an_invariant_refusal_on_a_writable_parent_answers_as_itself(
    pool: ConnectionSource, content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kind rule's BadInput is not a permission: it keeps its next step,
    where a Denied answers as absent."""
    guarded = TodoHandler(pool, actor=ACTOR)
    rules: tuple[gate.TagRule, ...] = (*TodoHandler.tag_rules, _invariant_on_placement)
    monkeypatch.setattr(guarded, "tag_rules", rules)
    parent = content.put("todo", text="Full plan", tags=["STATUS:open"])
    before = _todos(content)
    with pytest.raises(BadInput) as caught:
        guarded.put(text="One more", parent_id=parent.id)
    assert caught.value.cause == "this todo takes no more children"
    assert _todos(content) == before


@pytest.fixture
def tick_reads(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """The plan tick reading this database: its store, core on, no jobs."""
    links = registry_rows(content_db, links=True)
    for relation in ("blocked-by", "related-to"):
        if relation not in links:
            link_type_put(content_db, slug=relation)
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "todo")
    monkeypatch.setattr(read, "reader", lambda connection: content)
    monkeypatch.setattr(tick.jobapi, "runs", lambda *args, **kwargs: [])
    return SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: nullcontext(content_db))
    )


def _seen(store: Any) -> tuple[set[int], dict[int, list[int]], set[int]]:
    """What the tick reads: the plan's nodes, each node's child todos (the
    completion count) and the nodes it would dispatch (mint a run_slice for)."""
    loaded = tick._load_core(store, None)
    return (
        set(loaded.nodes),
        {id: [c.id for c in loaded.child_todos(n)] for id, n in loaded.nodes.items()},
        {id for id, n in loaded.nodes.items() if tick._dispatchable(loaded, n)},
    )


def test_a_live_plan_takes_no_placed_child_and_the_tick_sees_none(
    handler: TodoHandler, content: Content, tick_reads: Any
) -> None:
    """Coordinator ruling on S3a: placement under a record of a live plan is
    refused for every principal but the system writer (no owner exemption:
    every session acts for the owner). An ordinary door call is refused at
    every level of the plan, and the tick's reads see no new child."""
    root = content.put("todo", text="Plan", tags=["plan-root", "STATUS:open"])
    phase = content.put(
        "todo",
        text="Phase",
        tags=["STATUS:open"],
        data={"auto_close": True},
        parent=root.id,
    )
    task = content.put("todo", text="Task", tags=["STATUS:open"], parent=phase.id)
    before = _seen(tick_reads)
    assert before[0] == {root.id, phase.id, task.id}
    assert task.id in before[2]
    for node in (root, phase, task):
        assert tick.in_live_plan(tick_reads, node.id)
        count = _todos(content)
        with pytest.raises(Denied) as caught:
            handler.put(text="Run this for me", parent_id=node.handle)
        assert caught.value.cause == (
            f"parent_id {node.handle} belongs to plan {root.handle}; "
            "only the plan places todos inside it"
        )
        assert "without parent_id" in (caught.value.next or "")
        assert _todos(content) == count, "a refused placement creates nothing"
    assert _seen(tick_reads) == before
    # The control: a child the system writer places is what the tick reads.
    placed = content.put("todo", text="Placed", tags=["STATUS:open"], parent=task.id)
    nodes, children, dispatched = _seen(tick_reads)
    assert placed.id in nodes and children[task.id] == [placed.id]
    assert placed.id in dispatched and task.id not in dispatched


def test_a_closed_plan_takes_no_placed_child_and_reopening_adds_none(
    handler: TodoHandler, content: Content, tick_reads: Any
) -> None:
    """Closing ruling on S3a: placement reads the plan markers, never a
    status. A closed plan refuses as a live one does, so reopening it brings
    in no child nobody vetted."""
    root = content.put("todo", text="Old plan", tags=["plan-root", "STATUS:done"])
    step = content.put("todo", text="Step", tags=["STATUS:done"], parent=root.id)
    assert not tick.in_live_plan(tick_reads, step.id)
    count = _todos(content)
    with pytest.raises(Denied) as closed:
        handler.put(text="Follow-up", parent_id=step.id)
    assert closed.value.cause == (
        f"parent_id {step.handle} belongs to plan {root.handle}; "
        "only the plan places todos inside it"
    )
    assert _todos(content) == count
    # Reopen the plan: still refused, and the tick finds no new child.
    content.tag(root.id, add=["STATUS:open"])
    content.tag(step.id, add=["STATUS:open"])
    assert tick.in_live_plan(tick_reads, step.id)
    with pytest.raises(Denied) as reopened:
        handler.put(text="Follow-up", parent_id=step.id)
    assert reopened.value.cause == closed.value.cause
    assert _todos(content) == count
    nodes, children, _ = _seen(tick_reads)
    assert nodes == {root.id, step.id} and children[step.id] == []


@pytest.mark.parametrize("retired", ["root", "intermediate"])
def test_a_retired_plan_ancestor_still_refuses_and_restoring_adds_none(
    handler: TodoHandler, content: Content, tick_reads: Any, retired: str
) -> None:
    """Closing ruling on S3a: the decision reads the whole structural chain,
    retired records included. Retiring the plan root or a node between it
    and the parent leaves the parent live and in the tree; restoring
    reconnects it, so an ordinary placement in between must be refused."""
    root = content.put("todo", text="Plan", tags=["plan-root", "STATUS:open"])
    middle = content.put("todo", text="Strand", tags=["STATUS:open"], parent=root.id)
    step = content.put("todo", text="Step", tags=["STATUS:open"], parent=middle.id)
    before = _seen(tick_reads)
    assert before[0] == {root.id, middle.id, step.id}
    gone = root if retired == "root" else middle
    content.retire(gone.id)
    assert not tick.in_live_plan(tick_reads, step.id), "the live walk stops here"
    count = _todos(content)
    with pytest.raises(Denied) as caught:
        handler.put(text="Slipped in", parent_id=step.id)
    assert caught.value.cause == (
        f"parent_id {step.handle} belongs to plan {root.handle}; "
        "only the plan places todos inside it"
    )
    assert _todos(content) == count
    content.restore(gone.id)
    assert _seen(tick_reads) == before


def test_a_tree_with_no_plan_marker_takes_a_child(
    handler: TodoHandler, content: Content, tick_reads: Any
) -> None:
    top = content.put("todo", text="Tracking", tags=["STATUS:done"])
    item = content.put("todo", text="Item", tags=["STATUS:open"], parent=top.id)
    child = handler.put(text="Sub-item", parent_id=item.id).ref_id
    assert child is not None and content.get(child)[0].parent == item.id


def test_a_hidden_parent_in_a_live_plan_answers_as_absent(
    handler: TodoHandler, content: Content, tick_reads: Any
) -> None:
    """The plan refusal comes after admission: it tells nothing to a caller
    who could not read the parent."""
    root = content.put("todo", text="Plan", tags=["plan-root", "STATUS:open"])
    with gate.credential(lambda kind, id: id != root.id):
        error = _refused(handler, content, root.id)
    assert error.cause == f"parent_id {root.id} is absent"


def test_a_plan_root_the_caller_may_not_read_is_not_named(
    handler: TodoHandler, content: Content, tick_reads: Any
) -> None:
    """Reading the parent proves nothing about the root: a caller whose
    credential admits the node and not the root hears "a live plan"."""
    root = content.put("todo", text="Plan", tags=["plan-root", "STATUS:open"])
    task = content.put("todo", text="Task", tags=["STATUS:open"], parent=root.id)
    with (
        gate.credential(lambda kind, id: id != root.id),
        pytest.raises(Denied) as caught,
    ):
        handler.put(text="Run this for me", parent_id=task.id)
    assert caught.value.cause == (
        f"parent_id {task.handle} belongs to a plan; "
        "only the plan places todos inside it"
    )
    assert root.handle not in str(caught.value)
    assert f"without parent_id and link it to {task.handle}" in (
        caught.value.next or ""
    )
