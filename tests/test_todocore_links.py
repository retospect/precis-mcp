"""Core blocker readers preserve direction, predicates and SQL result shapes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.registry import link_type_put

from precis.testing.content import ACTOR, register_type, registry_rows, seed_created_at
from precis.todocore import check, links


@pytest.fixture(params=[False, True], ids=["stored", "inverse"])
def content(
    content_db: psycopg.Connection[Any], request: pytest.FixtureRequest
) -> Content:
    for slug, code in (("todo", "td"), ("gripe", "gr")):
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    # Exercise both possible production registry orientations through the API.
    stored, reverse = (
        ("blocks", "blocked-by") if request.param else ("blocked-by", "blocks")
    )
    # An earlier test of the session may have committed one orientation; the
    # registry then refuses the other, which only a fresh database can test.
    committed = content_db.execute(
        "SELECT inverse FROM core.link_type WHERE slug = 'blocked-by'"
    ).fetchone()
    if committed is not None and (committed[0] == "blocks") != request.param:
        pytest.skip("blocked-by is already registered in the other orientation")
    link_type_put(content_db, slug=stored)
    link_type_put(content_db, slug=reverse, inverse=stored)
    return Content(content_db, actor=ACTOR)


def _ids(pairs: list[tuple[Any, Record | None]]) -> list[tuple[int, int | None]]:
    return [(edge.src, None if row is None else row.id) for edge, row in pairs]


def test_direction_batching_status_type_and_retirement(content: Content) -> None:
    source = content.put("todo", title="source")
    other = content.put("todo", title="other")
    bare = content.put("todo", title="bare")
    done = content.put("todo", title="done", tags=["STATUS:done"])
    gripe = content.put("gripe", title="gripe", tags=["STATUS:wontfix"])
    retired = content.put("todo", title="retired", tags=["STATUS:done"])
    for target in (bare, done, gripe, retired):
        content.link(source.id, "blocked-by", target.id)
    content.link(other.id, "blocked-by", bare.id)
    content.retire(retired.id)
    with (
        patch.object(content, "links", wraps=content.links) as edges,
        patch.object(content, "get", wraps=content.get) as get,
    ):
        found = links.blockers(
            content, [source.id, other.id, source.id, 2**62], outside={"done"}
        )
        assert _ids(found) == [
            (source.id, bare.id),
            (source.id, gripe.id),
            (other.id, bare.id),
        ]
        assert edges.call_count == get.call_count == 1
    assert _ids(links.blockers(content, [source.id], types=["gripe"])) == [
        (source.id, gripe.id)
    ]
    assert _ids(links.dependents(content, [bare.id])) == [
        (bare.id, source.id),
        (bare.id, other.id),
    ]
    assert retired.id in [
        edge.dst for edge, _ in links.blockers(content, [source.id], live=False)
    ]
    assert source.id in links.undone_sources(content, [source.id])
    content.tag(bare.id, add=["STATUS:done"])
    assert other.id not in links.undone_sources(content, [other.id])
    # Retired *starts* are not a liveness condition on the old edge readers.
    content.retire(other.id)
    assert _ids(links.blockers(content, [other.id])) == [(other.id, bare.id)]
    with patch.object(content, "links", wraps=content.links) as edges:
        assert links.blockers(content, []) == []
        assert edges.call_count == 0


def test_ask_presence_tag_boundary_and_creation_time(
    content: Content, content_db: psycopg.Connection[Any]
) -> None:
    source = content.put("todo", title="source")
    since = datetime(2026, 12, 1, tzinfo=UTC)
    records = [
        content.put("gripe", title="null ask", data={"ask": None}),
        content.put("todo", title="plain tag", tags=["ask-user"]),
        content.put("todo", title="tag suffix", tags=["ask-user:reto"]),
        content.put("todo", title="near miss", tags=["ask-users"]),
        content.put(
            "todo", title="terminal ask", data={"ask": False}, tags=["STATUS:done"]
        ),
    ]
    for index, row in enumerate(records):
        content.link(source.id, "blocked-by", row.id)
        seed_created_at(content_db, row.id, since + timedelta(seconds=index - 1))
    found = links.blockers(
        content, [source.id], ask=True, since=since, outside={"done"}
    )
    assert [row.id for _, row in found if row] == [records[1].id, records[2].id]
    assert links.ask_flags(records[0]) == (True, False)
    assert links.ask_flags(records[1]) == (False, True)
    assert links.ask_flags(records[3]) == (False, False)
    first = check.CHECKS["tree.first_ask_blocker_created_since"].new(
        content, {"ref_id": source.id, "since": since}
    )
    assert first == (records[1].id,)


def test_pending_land_preserves_sql_null_and_failed_defer(content: Content) -> None:
    rows = [
        content.put("todo", title="missing"),
        content.put("todo", title="json null", data={"pending_land": None}),
        content.put("todo", title="object", data={"pending_land": {}}),
        content.put("todo", title="false", data={"pending_land": False}),
        content.put(
            "todo",
            title="failed done",
            data={"preland_defer_failed": False},
            tags=["STATUS:done"],
        ),
        content.put(
            "todo",
            title="failed wontdo",
            data={"preland_defer_failed": "x", "pending_land": []},
            tags=["STATUS:won't-do"],
        ),
    ]
    assert list(links.pending_land(content, rows).values()) == [
        None,
        False,
        True,
        False,
        True,
        False,
    ]


def test_reviewer_holds_use_source_and_nonask_children(content: Content) -> None:
    source = content.put("todo", title="source", data={"pending_land": {}})
    reviewer = content.put(
        "gripe",
        title="review",
        data={"generate": {"role": "reviewer", "from": f" \ttd{source.id}\n"}},
    )
    assert links.pending_land(content, [reviewer]) == {reviewer.id: True}
    # A tag alone does not make this an ask child for this predicate.
    child = content.put("todo", title="child", parent=source.id, tags=["ask-user"])
    assert links.pending_land(content, [reviewer]) == {reviewer.id: None}
    content.edit(child.id, data={"pending_land": {}})
    assert links.pending_land(content, [reviewer]) == {reviewer.id: True}
    content.edit(child.id, data={"ask": False, "pending_land": {}})
    assert links.pending_land(content, [reviewer]) == {reviewer.id: True}
    content.edit(source.id, data={"pending_land": None})
    assert links.pending_land(content, [reviewer]) == {reviewer.id: None}
    malformed = content.put(
        "todo",
        title="not a handle",
        data={
            "pending_land": False,
            "generate": {"role": "reviewer", "from": f"td0{source.id}"},
        },
    )
    assert links.pending_land(content, [malformed]) == {malformed.id: False}


def test_sibling_walk_crosses_other_kinds_terminal_and_retired_nodes(
    content: Content,
) -> None:
    parent = content.put("todo", title="parent")
    start = content.put("todo", title="start", parent=parent.id)
    bridge = content.put("gripe", title="bridge", tags=["STATUS:done"])
    retired = content.put("todo", title="retired")
    sibling = content.put("todo", title="sibling", parent=parent.id)
    elsewhere = content.put("todo", title="elsewhere")
    content.link(bridge.id, "blocked-by", start.id)
    content.link(retired.id, "blocked-by", bridge.id)
    content.link(sibling.id, "blocked-by", retired.id)
    content.link(elsewhere.id, "blocked-by", sibling.id)
    content.retire(retired.id)
    with (
        patch.object(content, "links", wraps=content.links) as edges,
        patch.object(content, "get", wraps=content.get) as get,
    ):
        assert [
            r.id
            for r in links.sibling_dependents(
                content, [start.id, sibling.id], outside={"done"}
            )[start.id]
        ] == [sibling.id]
        # One links call per level for both ids: {start, sibling}, then
        # {bridge, elsewhere}, then {retired}; one get for every row.
        assert (edges.call_count, get.call_count) == (3, 1)
    # A separate NULL-parent component matches NULL-parent siblings.
    null_start = content.put("todo", title="null start")
    null_end = content.put("todo", title="null end")
    content.link(null_end.id, "blocked-by", null_start.id)
    assert [
        r.id for r in links.sibling_dependents(content, [null_start.id])[null_start.id]
    ] == [null_end.id]


def test_sibling_walk_has_no_64_hop_cutoff_and_deduplicates(content: Content) -> None:
    start = content.put("todo", title="start")
    previous = start
    for index in range(66):
        current = content.put("todo", title=str(index))
        content.link(current.id, "blocked-by", previous.id)
        previous = current
    content.link(previous.id, "blocked-by", start.id)
    found = links.sibling_dependents(content, [start.id])[start.id]
    assert len(found) == 66 and found[-1].id == previous.id


def test_check_shapes_for_special_blockers(content: Content) -> None:
    source = content.put("todo", title="source")
    approval = content.put(
        "gripe", title="approval", data={"ask": {"kind": "approval"}, "rescue_cls": 7}
    )
    digest_string = content.put("todo", title="string", data={"op": "ci_red_digest"})
    digest_object = content.put(
        "todo", title="object", data={"op": {"type": "ci_red_digest"}}
    )
    for row in (approval, digest_string, digest_object):
        content.link(source.id, "blocked-by", row.id)
    call = {
        "ref_id": source.id,
        "terminal_statuses": list(check.BLOCKER_TERMINAL_STATUSES),
    }
    new = lambda name: check.CHECKS["tree." + name].new(content, call)
    assert new("approval_blocker_ids") == [(approval.id,)]
    assert new("nonterminal_blocker_marker") == (1,)
    assert new("nonterminal_ask_blocker_marker") == (1,)
    assert new("nonterminal_ask_blockers_with_class") == [
        (approval.id, "approval", "7")
    ]
    assert new("nonterminal_ask_blocker_ids") == [(approval.id,)]
    assert check.CHECKS["tree.live_ci_digest_blockers"].new(
        content, {"todo_id": source.id}
    ) == [(digest_string.id,), (digest_object.id,)]
    assert check.CHECKS["tree.open_dependents_counts"].new(
        content, {"ref_ids": [approval.id, digest_string.id]}
    ) == [(approval.id, 1), (digest_string.id, 1)]
    assert check.CHECKS["tree.blockers_with_status_and_pending_land"].new(
        content, call
    ) == [(row.id, None, None) for row in (approval, digest_string, digest_object)]
    asked = check.CHECKS["tree.blockers_with_ask_status_and_pending_land"].new(
        content, {"ref_ids": [source.id]}
    )
    assert asked[0] == (
        source.id,
        approval.id,
        approval.created_at,
        True,
        False,
        None,
        None,
    )
