"""The gated plan tick loader, its run adapter and read-only comparison."""

from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record, Tagging, TreeHop
from mcp_dispatch_pg.registry import link_type_put

from precis import jobapi
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.todocore import check, plan, read
from precis.workers.job_types import plan_dispatch as tick

AT = datetime(2026, 1, 1, tzinfo=UTC)


def _runs(*pool: jobapi.Run) -> Mock:
    """A jobapi.runs fake answering each Where(parent=...) from ``pool``."""

    def runs(conn: Any, where: jobapi.Where, *, order: str) -> list[jobapi.Run]:
        asked = where.parent
        parents = {asked} if isinstance(asked, int) else set(asked or [])
        return [r for r in pool if r.parent in parents]

    return Mock(side_effect=runs)


def _run(**changes: Any) -> jobapi.Run:
    values: dict[str, Any] = dict(
        id=100,
        record=90,
        attempt=1,
        retry_of=None,
        parent=1,
        job_type="run_slice",
        executor="job_inproc",
        target_host=None,
        params={"todo_id": 1},
        requires={},
        origin="background",
        share_key="sample",
        prio=3,
        score=None,
        idem_key=None,
        state="succeeded",
        queued_at=AT + timedelta(seconds=5),
        due_at=AT,
        wake=None,
        claimed_by=None,
        claimed_at=None,
        lease_until=None,
        code=None,
        reclaims=0,
        reserved=None,
        handle=None,
        handle_open=False,
        deadline=None,
        started_at=AT,
        finished_at=AT + timedelta(seconds=10),
        error="failure detail",
        footprint=None,
        summary=None,
        data={"model": "sample-model", "usage": {"cost_usd": 1}},
        created_at=AT,
        created_by="worker",
    )
    values.update(changes)
    return jobapi.Run(**values)


def _record(id: int, parent: int | None = None, **changes: Any) -> Record:
    values: dict[str, Any] = dict(
        id=id,
        handle=f"td{id}",
        type="todo",
        title=f"todo {id}",
        text=None,
        data={},
        root=1,
        parent=parent,
        pos=None,
        owner=None,
        created_at=AT,
        created_by="worker",
        edited_at=None,
        edited_by=None,
        retired_at=None,
        replaced_by=None,
        hash=b"",
        blob=None,
        bytes=None,
        tags=[],
        state={},
    )
    values.update(changes)
    return Record(**values)


def _store(connection: Any) -> Any:
    return SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: nullcontext(connection))
    )


def test_job_meta_rebuild_keeps_tick_keys_and_iso_times() -> None:
    scratch: dict[str, Any] = {key: {"kept": True} for key in tick.PLAN_JOB_META_KEYS}
    scratch.update(lane="stale", finished_at="stale", error="stale")
    run = _run(data=scratch)
    meta = tick._plan_job_meta(run)
    assert meta == {
        "job_type": scratch["job_type"],
        "executor": run.executor,
        "params": scratch["params"],
        "idem_key": None,
        "origin": run.origin,
        "requires": {},
        **scratch,
        "lane": "sample",
        "finished_at": "2026-01-01T00:00:10+00:00",
        "error": "failure detail",
        "wall_s": 10.0,
    }
    assert tick._parse_ts(meta["finished_at"]) == run.finished_at
    assert scratch["lane"] == "stale"
    pending = tick._plan_job_meta(
        _run(data={}, finished_at=None, error=None, share_key=None)
    )
    assert not {"finished_at", "lane", "error"} & pending.keys()
    assert meta.keys() >= tick.PLAN_JOB_META_KEYS


def test_normalize_plan_sorts_children_blockers_and_preserves_meta_presence() -> None:
    todo = tick._Node(
        1,
        "todo",
        None,
        "root",
        {"halt": False, "empty": None},
        "open",
        AT,
        None,
        0,
        1,
        open_tags={"waiting-for:x": AT.replace(microsecond=123)},
        children=[100, 2],
    )
    job = tick._plan_job_node(_run(data={"model": "x", "unread": 1}), 1, 1)
    blocker = tick._Blocker(5, "open", True, AT, True)
    loaded = tick._Plan([1], {100: job, 1: todo}, {1: [blocker]})
    result = check.normalize_plan(loaded)
    assert result[1]["nodes"][1] == {
        "kind": "todo",
        "parent": None,
        "title": "root",
        "status": "open",
        "prio": None,
        "depth": 0,
        "root": 1,
        "created_at": AT,
        "open_tags": {"waiting-for:x": AT},
        "children": [2, 100],
        "meta": {"empty": None, "halt": False},
    }
    assert "unread" not in result[1]["nodes"][100]["meta"]
    assert result[1]["blockers"] == {1: [(5, "open", True, AT, True)]}
    todo.open_tags["waiting-for:x"] = AT.replace(microsecond=999)
    todo.children.reverse()
    assert result == check.normalize_plan(loaded)
    todo.meta.pop("empty")
    assert result != check.normalize_plan(loaded)


def test_subtree_keeps_nested_roots_stops_at_other_kinds_and_ten_edges() -> None:
    rows = {1: _record(1, tags=["plan-root"])}
    for id in range(2, 13):
        rows[id] = _record(id, id - 1, tags=["plan-root"] if id == 3 else [])
    rows[20] = _record(20, 1, type="gripe")
    rows[21] = _record(21, 20)
    content = Mock(spec=Content)

    def tree(starts: list[int], **kw: Any) -> list[TreeHop]:
        assert kw == {"down": True, "depth": 1}
        return [TreeHop(id, 0, None) for id in starts] + [
            TreeHop(row.id, 1, row.parent)
            for row in rows.values()
            if row.parent in starts
        ]

    content.tree.side_effect = tree
    content.get.side_effect = lambda ids, **kw: [rows[id] for id in ids]
    with plan.measure_subtrees() as sizes:
        found = plan.subtree(content, 1)
    assert [(r.id, depth) for r, depth in found] == [
        (id, id - 1) for id in range(1, 12)
    ]
    assert content.tree.call_count == 10
    assert all(20 not in call.args[0] for call in content.tree.call_args_list)
    assert sizes == [11]
    assert plan.subtree(content, 20) == []


def test_core_load_uses_one_reader_and_batched_job_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = Mock()
    conn.execute.side_effect = AssertionError("core loader must not use raw SQL")
    content = Mock(spec=Content)
    reader = Mock(return_value=content)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", reader)
    root = _record(1, tags=["plan-root", "PRIO:2"])
    child = _record(2, 1, state={"factory.halt": {"why": "wait"}})
    nested = _record(3, 2, tags=["plan-root"])
    leaf = _record(4, 3)
    monkeypatch.setattr(plan, "live_roots", lambda c: [1, 3])
    monkeypatch.setattr(plan, "metadata_candidates", lambda c, **kw: [])
    monkeypatch.setattr(
        tick.todocore_status, "live_statuses", lambda c, ids, **kw: dict.fromkeys(ids)
    )
    monkeypatch.setattr(
        plan,
        "subtree",
        lambda c, id: (
            [(root, 0), (child, 1), (nested, 2), (leaf, 3)]
            if id == 1
            else [(nested, 0), (leaf, 1)]
        ),
    )
    # A coordinator job owns a job: the child names its parent's record.
    runs = _runs(_run(parent=2), _run(id=101, record=91, parent=90))
    monkeypatch.setattr(jobapi, "runs", runs)
    content.tags.return_value = [
        Tagging(2, "waiting-for:x", "waiting-for", AT, "worker", None),
        Tagging(2, "STATUS:open", "STATUS", AT, "worker", None),
        Tagging(90, "void:sample", "void", AT, "worker", None),
    ]
    blockers = Mock(return_value=[(2, 5, AT, True, False, None, True)])
    monkeypatch.setattr(tick.todocore_links, "blocker_asks", blockers)
    loaded = tick._load(_store(conn))
    assert loaded.roots == [1]
    assert set(loaded.nodes) == {1, 2, 3, 4, 100, 101}
    assert loaded.nodes[101].depth == 3 and loaded.nodes[101].root == 1
    assert loaded.nodes[3].root == 1 and loaded.nodes[3].depth == 2
    assert loaded.nodes[2].meta == {"halt": {"why": "wait"}}
    assert loaded.nodes[2].open_tags == {"waiting-for:x": AT}
    assert sorted(loaded.nodes[2].children) == [3, 100]
    job = loaded.nodes[100]
    assert (
        job.kind,
        job.parent_id,
        job.title,
        job.created_at,
        job.prio,
        job.depth,
        job.root,
    ) == (
        "job",
        2,
        "",
        AT,
        3,
        2,
        1,
    )
    assert tick._voided(job)
    assert job.meta["lane"] == "sample"
    assert loaded.blockers == {2: [tick._Blocker(5, "open", True, AT, True)]}
    assert [c.args[1].parent for c in runs.call_args_list] == [
        [1, 2, 3, 4],
        [90, 100],
        [91, 101],
    ]
    reader.assert_called_once_with(conn)
    blockers.assert_called_once_with(content, [1, 2, 3, 4, 100, 101], land=True)


@pytest.fixture
def content(
    content_db: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Content:
    for slug, code in (("todo", "td"), ("gripe", "gr")):
        if slug not in registry_rows(content_db):
            register_type(content_db, type=slug, code=code)
    if not content_db.execute(
        "SELECT 1 FROM core.link_type WHERE slug = %s", ("blocked-by",)
    ).fetchone():
        link_type_put(content_db, slug="blocked-by")
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    return Content(content_db, actor=ACTOR)


def test_core_fixture_load_tags_blockers_state_and_kind_barrier(
    content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = content.put("todo", title="root", tags=["plan-root", "PRIO:2"])
    child = content.put(
        "todo", title="child", parent=root.id, tags=["claimed-by:sample"]
    )
    nested = content.put("todo", title="nested", parent=child.id, tags=["plan-root"])
    leaf = content.put("todo", title="leaf", parent=nested.id)
    gripe = content.put("gripe", title="barrier", parent=root.id)
    hidden = content.put("todo", title="behind barrier", parent=gripe.id)
    blocker = content.put(
        "todo",
        title="ask",
        tags=["ask-user"],
        data={"ask": {}, "pending_land": {"head": "sample"}},
    )
    content.link(child.id, "blocked-by", blocker.id)
    content.state(child.id, "factory.halt", {"why": "wait"})
    content.tag(child.id, add=["expired"], expires_at=AT)
    tag_at = next(
        t.set_at for t in content.tags(child.id) if t.name == "claimed-by:sample"
    )
    monkeypatch.setattr(read, "reader", lambda conn: content)
    # job.run is not installed by the core fixture; exercise its Run contract
    # through the same jobapi seam used by both implementations.
    job_id = max(root.id, child.id, nested.id, leaf.id, blocker.id, hidden.id) + 1000
    runs = _runs(_run(id=job_id, parent=leaf.id, record=None))
    monkeypatch.setattr(jobapi, "runs", runs)
    loaded = tick._load(_store(content_db), roots=[root.id, nested.id])
    assert loaded.roots == [root.id]
    assert set(loaded.nodes) == {root.id, child.id, nested.id, leaf.id, job_id}
    assert gripe.id not in loaded.nodes and hidden.id not in loaded.nodes
    assert loaded.nodes[nested.id].root == root.id
    assert loaded.nodes[leaf.id].depth == 3
    assert loaded.nodes[root.id].prio == 2
    assert loaded.nodes[child.id].meta == {"halt": {"why": "wait"}}
    assert loaded.nodes[child.id].open_tags == {"claimed-by:sample": tag_at}
    assert loaded.nodes[job_id].depth == 4
    assert loaded.nodes[job_id].meta["finished_at"] == "2026-01-01T00:00:10+00:00"
    assert loaded.blockers[child.id][0].id == blocker.id
    assert loaded.blockers[child.id][0].is_ask
    assert loaded.blockers[child.id][0].pending_land
    assert runs.call_args_list[0].args == (
        content_db,
        jobapi.Where(parent=sorted([root.id, child.id, nested.id, leaf.id])),
    )


def test_load_check_does_not_hide_job_change_behind_known_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    todo = tick._Node(
        1, "todo", None, "root", {}, "open", AT, None, 0, 1, open_tags={"expired": AT}
    )
    job = tick._plan_job_node(_run(), 1, 1)
    old = check.normalize_plan(tick._Plan([1], {1: todo, 100: job}, {}))
    new = deepcopy(old)
    new[1]["nodes"][1]["open_tags"] = {}
    content = Mock(spec=Content)
    content.get.return_value = [_record(1)]
    monkeypatch.setattr(
        check, "_old_tag_rows", lambda conn, ids: [(1, "OPEN", "expired", True)]
    )
    monkeypatch.setattr(check, "_closed_gripes", lambda conn, ids: set())
    monkeypatch.setattr(
        check.queues, "live_plan_tag_values", lambda conn: [("plan:1",)]
    )
    args = (
        check.Inputs(copied_at=AT),
        {"roots": [1], "old_candidates": [1], "core_candidates": [1]},
        old,
        new,
        content,
        Mock(),
    )
    assert (
        check._load_reasons(*args) == "an expired tagging, which core does not return"
    )
    new[1]["nodes"][100]["meta"]["model"] = "different"
    assert check._load_reasons(*args) is None


def test_candidate_roots_reads_core_metadata_and_filters_task_and_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = Mock(spec=Content)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(plan, "live_roots", lambda c: [1, 2])
    candidates = Mock(return_value=[(3, {"auto_close": True}), (4, {"gate": None})])
    monkeypatch.setattr(plan, "metadata_candidates", candidates)
    statuses = Mock(return_value={1: "open", 3: "open"})
    monkeypatch.setattr(tick.todocore_status, "live_statuses", statuses)
    with patch.object(
        tick.todorows_queues, "live_plan_tag_values", side_effect=AssertionError
    ):
        assert tick._candidate_roots(Mock(), content=content) == [1, 3]
    assert statuses.call_args.args == (content, [1, 2, 3])
    candidates.assert_called_once_with(content, outside=tick.TERMINAL_TODO_STATUSES)


def test_job_reads_batch_parents_and_respect_the_ten_edge_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, content = Mock(), Mock(spec=Content)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", lambda c: content)
    rows = [(_record(1), 0)] + [(_record(id, 1), 1) for id in range(2, 1003)]
    rows.append((_record(2000, 1), 10))
    monkeypatch.setattr(plan, "subtree", lambda c, root: rows)
    content.tags.return_value = []
    monkeypatch.setattr(tick.todocore_links, "blocker_asks", lambda *a, **kw: [])
    runs = Mock(return_value=[])
    monkeypatch.setattr(jobapi, "runs", runs)
    loaded = tick._load(_store(conn), roots=[1])
    assert loaded.nodes[2000].depth == 10
    assert [len(call.args[1].parent) for call in runs.call_args_list] == [1000, 2]
    assert [id for call in runs.call_args_list for id in call.args[1].parent] == list(
        range(1, 1003)
    )
    runs.reset_mock()
    assert tick._load(_store(conn), roots=[]).nodes == {}
    runs.assert_not_called()


def test_loader_candidate_sample_is_seeded_and_includes_both_sides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = Mock(spec=Content)
    content.tags.return_value = []
    monkeypatch.setattr(check, "_pages", lambda *a, **kw: iter([]))
    monkeypatch.setattr(check, "_sample", lambda *a, **kw: [])
    monkeypatch.setattr(plan, "live_roots", lambda c: [])
    monkeypatch.setattr(jobapi, "runs", lambda *a, **kw: [])

    def candidates(conn: Any, **kw: Any) -> list[int]:
        return [1, 2, 3] if "content" not in kw else [3, 4, 5]

    monkeypatch.setattr(tick, "_candidate_roots", candidates)
    first = check.sample(content, copied_at=AT, seed=4, conn=Mock(), limit=3)
    again = check.sample(content, copied_at=AT, seed=4, conn=Mock(), limit=3)
    assert len(first.load_candidates) == 3
    assert first.load_candidates == again.load_candidates
    all_roots = check.sample(content, copied_at=AT, seed=4, conn=Mock(), limit=10)
    assert all_roots.load_candidates == [1, 2, 3, 4, 5]
    assert all_roots.load_old_candidates == [1, 2, 3]
    assert all_roots.load_core_candidates == [3, 4, 5]


@pytest.mark.parametrize("native", [False, True])
def test_old_check_uses_selected_job_source_and_an_independent_projection(
    native: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, content = Mock(), Mock(spec=Content)
    todo = tick._Node(1, "todo", None, "root", {}, "open", AT, None, 0, 1)
    old_job = tick._plan_job_node(_run(data={"model": "old"}), 1, 1)
    old_job.open_tags = {"void:old": AT}
    old = tick._Plan([1], {1: todo, 100: old_job}, {})

    def old_load(store: Any, roots: list[int]) -> Any:
        assert not read.on_core("todo")
        assert roots == [1]
        return old

    monkeypatch.setattr(tick, "_load", old_load)
    monkeypatch.setattr(jobapi, "on_run", lambda: native)
    runs = Mock(return_value=[_run(data={"model": "selected"})])
    monkeypatch.setattr(jobapi, "runs", runs)
    monkeypatch.setattr(read, "reader", lambda c: content)
    content.tags.return_value = [Tagging(90, "void:new", "void", AT, "worker", None)]
    monkeypatch.setattr(
        tick,
        "_plan_job_meta",
        Mock(side_effect=AssertionError("independent projection")),
    )
    result = check._load_old(conn, {"old_candidates": [1]})[1]["nodes"][100]
    assert result["meta"]["model"] == ("selected" if native else "old")
    assert result["open_tags"] == ({"void:new": AT} if native else {"void:old": AT})
    assert result["created_at"] == AT
    runs.assert_called_once_with(conn, jobapi.Where(parent=[1, 100]), order="oldest")


def test_load_check_samples_roots_together_and_refuses_bad_sample() -> None:
    inputs = check.Inputs(
        copied_at=AT,
        load_candidates=[1, 2, 3],
        load_old_candidates=[1, 2],
        load_core_candidates=[1, 3],
    )
    assert check.CHECKS["plan_dispatch.load"].calls(inputs) == [
        {
            "roots": [1, 2, 3],
            "old_candidates": [1, 2],
            "core_candidates": [1, 3],
        }
    ]
    with pytest.raises(SystemExit):
        check._arguments(
            [
                "plan_dispatch.load",
                "--sample",
                "0",
                "--database-url",
                "postgresql:///unused",
                "--report",
                "unused.md",
                "--copied-at",
                AT.isoformat(),
            ]
        )


def test_core_load_shows_attempt_state_and_plain_child_failed_in_tick_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, content = Mock(), Mock(spec=Content)
    monkeypatch.setattr(read, "on_core", lambda kind: True)
    monkeypatch.setattr(read, "reader", lambda c: content)
    root = _record(1, tags=["plan-root"], state={read.ATTEMPT_KEY: 2})
    child = _record(2, 1)
    monkeypatch.setattr(plan, "subtree", lambda c, id: [(root, 0), (child, 1)])
    monkeypatch.setattr(jobapi, "runs", _runs())
    content.tags.return_value = [
        Tagging(2, "child-failed", "child-failed", AT, "worker", None)
    ]
    monkeypatch.setattr(tick.todocore_links, "blocker_asks", lambda *a, **kw: [])
    loaded = tick._load(_store(conn), roots=[1])
    assert tick._attempt_tag(loaded.nodes[1]) == 2
    assert tick._attempt_tag(loaded.nodes[2]) == 0
    assert loaded.nodes[2].open_tags == {tick.CORE_CHILD_FAILED: AT}


def _load_reason(old_tags: dict[str, Any], new_tags: dict[str, Any], kind: str) -> Any:
    def plan_of(tags: dict[str, Any]) -> dict[int, Any]:
        node: dict[str, Any] = {
            "kind": kind,
            "parent": None,
            "title": "",
            "status": "open",
            "prio": None,
            "depth": 0,
            "root": 1,
            "created_at": AT,
            "open_tags": tags,
            "children": [],
            "meta": {},
        }
        return {1: {"nodes": {1: node}, "blockers": {}}}

    content = Mock(spec=Content)
    content.get.return_value = [] if kind == "job" else [_record(1)]
    with (
        patch.object(check, "_old_tag_rows", lambda conn, ids: []),
        patch.object(check, "_closed_gripes", lambda conn, ids: set()),
        patch.object(check.queues, "live_plan_tag_values", lambda conn: []),
    ):
        return check._load_reasons(
            check.Inputs(copied_at=AT + timedelta(days=1)),
            {"roots": [1], "old_candidates": [1], "core_candidates": [1]},
            plan_of(old_tags),
            plan_of(new_tags),
            content,
            Mock(),
        )


def test_load_reasons_for_job_tags_attempt_state_and_plain_child_failed() -> None:
    later = AT + timedelta(hours=1)
    assert _load_reason({"reaped:dead": AT}, {}, "job") == check.JOB_LEFT_OUT
    assert (
        _load_reason({"attempt:2": AT}, {"attempt:2": later}, "todo")
        == check.ATTEMPT_STATE
    )
    # A different count is a real difference, not a cut tag.
    assert _load_reason({"attempt:2": AT}, {"attempt:3": AT}, "todo") is None
    assert (
        _load_reason({"child-failed:77": AT}, {tick.CORE_CHILD_FAILED: AT}, "todo")
        == check.CHILD_FAILED_PLAIN
    )
    # Plain child-failed on core with nothing on old is a real difference.
    assert _load_reason({}, {tick.CORE_CHILD_FAILED: AT}, "todo") is None
    # Not backfilled on copied todos: the copy cut it.
    assert _load_reason({"child-failed:77": AT}, {}, "todo") == "a tag the copy cut"
