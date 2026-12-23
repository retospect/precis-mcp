"""Tree ownership, ancestor predicates and plan SQL shapes on core fixtures."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import psycopg
import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put

from precis.plans.nodes import plan_root as marker_root
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todo import TERMINAL_TODO_STATUSES
from precis.todocore import plan, read


@pytest.fixture
def content(content_db: psycopg.Connection[Any]) -> Content:
    for slug, code in (("todo", "td"), ("gripe", "gr")):
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    # An earlier test of the session may have committed it already.
    if not content_db.execute(
        "SELECT 1 FROM core.link_type WHERE slug = %s", ("related-to",)
    ).fetchone():
        link_type_put(content_db, slug="related-to")
    return Content(content_db, actor=ACTOR)


def test_root_at_self_parent_grandparent_nested_or_absent(content: Content) -> None:
    root = content.put("todo", title="root", tags=["plan-root"])
    parent = content.put("todo", title="parent", parent=root.id)
    child = content.put("todo", title="child", parent=parent.id)
    nested = content.put("todo", title="nested", parent=child.id, tags=["plan-root"])
    leaf = content.put("todo", title="nested leaf", parent=nested.id)
    bare = content.put("todo", title="bare")
    # Overlapping starts are deduplicated by tree; ownership still follows each
    # start's own chain, including the root that was itself another start.
    with patch.object(content, "tree", wraps=content.tree) as tree:
        assert plan.plan_roots(
            content, [leaf.id, child.id, root.id, parent.id, bare.id, 0]
        ) == {
            leaf.id: nested.id,
            child.id: root.id,
            root.id: root.id,
            parent.id: root.id,
            bare.id: None,
            0: None,
        }
        tree.assert_called_once_with(
            [leaf.id, child.id, root.id, parent.id, bare.id, 0], down=False, depth=64
        )
    assert plan.plan_root(content, nested.id) == nested.id
    assert plan.plan_roots(content, []) == {}


def test_members_cut_nested_roots_and_exclude_retired_todos(content: Content) -> None:
    root = content.put("todo", title="root", tags=["plan-root"])
    child = content.put("todo", title="untagged child", parent=root.id)
    nested = content.put("todo", title="nested", parent=child.id, tags=["plan-root"])
    leaf = content.put("todo", title="nested leaf", parent=nested.id)
    retired = content.put("todo", title="retired", parent=root.id)
    bridge = content.put("gripe", title="other kind", parent=root.id)
    through = content.put("todo", title="through other kind", parent=bridge.id)
    content.retire(retired.id)
    sizes: list[int] = []
    assert [r.id for r in plan.members(content, root.id, observe=sizes.append)] == [
        root.id,
        child.id,
        through.id,
    ]
    assert sizes == [6]  # Full live subtree, including nested plan and other kind.
    assert [r.id for r in plan.members(content, nested.id)] == [nested.id, leaf.id]
    assert plan.members(content, child.id) == []
    assert plan.members(content, 0) == []
    content.retire(root.id)
    assert root.id not in plan.live_roots(content)
    assert plan.members(content, root.id) == []


def test_unbounded_walks_continue_past_the_tree_api_depth_limit(
    content: Content,
) -> None:
    root = content.put("todo", title="root", tags=["plan-root", "repo:sample"])
    previous = root
    for index in range(67):
        previous = content.put("todo", title=str(index), parent=previous.id)
    assert plan.plan_root(content, previous.id) == root.id
    assert len(plan.members(content, root.id)) == 68
    assert len(plan.ancestors(content, [previous.id])[previous.id]) == 68
    assert len(plan.ancestor_markers(content, previous.id)) == 26
    assert plan.repo_tags(content, [previous.id]) == []


def test_ancestor_kind_filters_repo_depth_and_reviewer_rescue(content: Content) -> None:
    root = content.put(
        "todo", title="root", tags=["plan-root", "repo:outer", "rescue:wait"]
    )
    bridge = content.put("gripe", title="bridge", parent=root.id)
    child = content.put(
        "todo", title="child", parent=bridge.id, tags=["repo:inner", "repo:second"]
    )
    leaf = content.put("todo", title="leaf", parent=child.id)
    assert [r[0] for r in plan.ancestor_markers(content, leaf.id)] == [
        child.id,
        leaf.id,
    ]
    assert plan.repo_tags(content, [leaf.id]) == [
        (leaf.id, "repo:inner"),
        (leaf.id, "repo:second"),
    ]
    assert plan.under_rescue(content, [leaf.id], "preland_review") == [(leaf.id,)]
    content.tag(root.id, remove=["rescue:wait"])
    assert plan.under_rescue(content, [leaf.id], "preland_review") == []
    reviewer = content.put(
        "todo",
        title="reviewer",
        tags=["child-failed:check"],
        data={
            "generate": {"role": "reviewer", "from": f"td{child.id}"},
            "preland_review": True,
        },
    )
    assert plan.under_rescue(content, [leaf.id], "preland_review") == [(leaf.id,)]
    content.retire(reviewer.id)
    assert plan.under_rescue(content, [leaf.id], "preland_review") == []
    content.put(
        "todo",
        title="reviewer, core form",
        tags=["child-failed"],
        data={
            "generate": {"role": "reviewer", "from": f"td{child.id}"},
            "preland_review": True,
        },
    )
    assert plan.under_rescue(content, [leaf.id], "preland_review") == [(leaf.id,)]


def test_metadata_key_presence_includes_null_and_is_paged(content: Content) -> None:
    assert not set(plan.METADATA_KEYS) & read.STATE_KEYS.keys()
    rows = [
        content.put("todo", title=key, data={key: None}) for key in plan.METADATA_KEYS
    ]
    content.put("todo", title="unrelated", data={"other": True})
    dead = content.put("todo", title="retired", data={"gate": {}})
    content.retire(dead.id)
    content.put("todo", title="closed", data={"gate": {}}, tags=["STATUS:done"])
    assert plan.metadata_candidates(content, outside=("done",)) == [
        (r.id, {key: None}) for r, key in zip(rows, plan.METADATA_KEYS, strict=True)
    ]


def test_plan_shapes_build_defaults_target_liveness_and_ask_prefix(
    content: Content,
) -> None:
    target = content.put("todo", title="source")
    gripe = content.put("gripe", title="target")
    root = content.put(
        "todo", title="root", tags=["plan-root"], data={"source_todo": target.id}
    )
    content.link(root.id, "related-to", target.id)
    content.link(root.id, "related-to", gripe.id)
    build = content.put(
        "todo", title="build", parent=root.id, data={"op": {"type": "run_slice"}}
    )
    content.put(
        "todo",
        title="terminal build",
        parent=root.id,
        data={"op": "land_slice"},
        tags=["STATUS:done"],
    )
    content.put(
        "todo",
        title="non-code",
        parent=root.id,
        data={"op": "run_slice", "task_class": "research"},
    )
    ask = content.put("todo", title="ask", parent=root.id, tags=["ask-userfoo"])
    content.retire(gripe.id)  # The old JOIN did not filter target retirement.
    args: dict[str, Any] = dict(
        build_ops=["run_slice", "land_slice"],
        build_task_class="code",
        terminal_todo_statuses=TERMINAL_TODO_STATUSES,
        source_todo_key="source_todo",
        terminal_statuses=["done", "won't-do"],
    )
    assert plan.targets_and_builds(content, **args) == [
        (root.id, [gripe.id], [target.id], [build.id])
    ]
    assert plan.ask(plan.members(content, root.id), TERMINAL_TODO_STATUSES)
    content.tag(ask.id, add=["STATUS:done"])
    assert not plan.ask(plan.members(content, root.id), TERMINAL_TODO_STATUSES)
    content.tag(build.id, add=["STATUS:done"])
    assert plan.targets_and_builds(content, **args) == [
        (root.id, [gripe.id], [target.id], None)
    ]


def _placement_root(conn: psycopg.Connection[Any], id: int) -> int | None:
    """The plan root placement would name for this parent, read as placement reads it."""
    return marker_root(plan.chain_markers(plan.chain(read.reader(conn), id)))


def test_membership_tracks_nearest_root_and_placement_protects_the_whole_tree(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    root = content.put("todo", title="root", tags=["plan-root"])
    child = content.put("todo", title="child", parent=root.id)
    nested = content.put("todo", title="nested", parent=child.id, tags=["plan-root"])
    leaf = content.put("todo", title="nested leaf", parent=nested.id)
    bridge = content.put("gripe", title="bridge", parent=root.id)
    through = content.put("todo", title="through other kind", parent=bridge.id)
    bare = content.put("todo", title="bare")
    members = {
        r: [m.id for m in plan.members(content, r)] for r in (root.id, nested.id)
    }
    assert members[root.id] == [root.id, child.id, through.id]
    assert members[nested.id] == [nested.id, leaf.id]
    for owner, ids in members.items():
        for id in ids:
            assert plan.plan_root(content, id) == owner, id
            # Placement checks the outer boundary, including the nested plan.
            assert _placement_root(content_db, id) == root.id, id
    assert plan.plan_root(content, bare.id) is None
    assert _placement_root(content_db, bare.id) is None


def test_placement_still_names_a_closed_or_retired_root(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    root = content.put("todo", title="root", tags=["plan-root"])
    middle = content.put("todo", title="middle", parent=root.id)
    leaf = content.put("todo", title="leaf", parent=middle.id)
    content.tag(root.id, add=["STATUS:done"])
    assert _placement_root(content_db, leaf.id) == root.id
    content.retire(middle.id)
    content.retire(root.id)
    assert plan.members(content, root.id) == []
    assert _placement_root(content_db, leaf.id) == root.id
