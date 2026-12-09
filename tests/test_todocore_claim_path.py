"""Claim and finish use core content and runs with every old store door poisoned."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from mcp_dispatch_pg import Content, Record, TreeHop

from precis import jobapi, jobrun
from precis.plans import lanes
from precis.store import Store
from precis.todo import BLOCKER_TERMINAL_STATUSES
from precis.todocore import check, claim, read
from precis.utils import job_bubble
from precis.workers import claim_gates, claim_pause, pass_runs, run_state, state_runs
from precis.workers.claim_runs import Admission
from precis.workers.executors import _common as common
from precis.workers.job_types import plan_dispatch as tick
from tests.test_claim_order import _NOW as NOW
from tests.test_claim_order import _run
from tests.test_todocore_load import _record
from tests.test_todocore_tick_writes import _poison


class Core:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[int, Record] = {}
        self.edges: list[tuple[int, str, int]] = []
        self.jobs: list[jobrun.Run] = []
        self.conn = Mock()
        self.conn.execute.side_effect = AssertionError("raw SQL on core claim read")
        self.conn.transaction.side_effect = lambda: nullcontext()
        self.content = Mock(spec=Content)
        self.content.get.side_effect = self.get
        self.content.find.side_effect = self.find
        self.content.links.side_effect = self.links
        self.content.tree.side_effect = self.tree
        self.content.tags.side_effect = lambda ids: [
            SimpleNamespace(record=id, name=tag, set_at=NOW)
            for id in ids
            if id in self.rows
            for tag in self.rows[id].tags
        ]
        self.store = Mock(spec=Store)
        _poison(self.store, monkeypatch)
        self.store.pool = SimpleNamespace(connection=lambda: nullcontext(self.conn))
        # Transaction acquisition is allowed; Store content methods stay poisoned.
        self.store.tx = lambda: nullcontext(self.conn)
        monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,gripe")
        monkeypatch.setenv("PRECIS_JOB_RUN", "1")
        monkeypatch.setattr(read, "reader", lambda c: self.reader(c))
        monkeypatch.setattr(jobapi, "runs", self.runs)
        monkeypatch.setattr(jobapi, "count", self.count)
        monkeypatch.setattr(
            jobapi,
            "try_hold",
            lambda conn, id: next((run for run in self.jobs if run.id == id), None),
        )
        monkeypatch.setattr(tick, "_overlap_hold_max_runs", lambda store: 3)

    def reader(self, connection: Any) -> Content:
        assert connection is self.conn
        return self.content

    def get(self, ids: Any, **kw: Any) -> list[Record]:
        assert kw.get("follow") is False
        return [
            self.rows[id]
            for id in ([ids] if isinstance(ids, int) else ids)
            if id in self.rows
        ]

    def find(self, **kw: Any) -> Any:
        rows = [
            row
            for row in self.rows.values()
            if row.type == kw["types"]
            and (kw.get("retired") or row.retired_at is None)
            and ("parent" not in kw or row.parent == kw["parent"])
            and ("under" not in kw or (row.root == kw["under"] and row.parent is None))
            and set(kw.get("tags", [])) <= set(row.tags)
        ]
        if "count" in kw:
            namespace = kw["count"]
            counts: dict[str, int] = {}
            for row in rows:
                for tag in row.tags:
                    if tag.startswith(namespace + ":"):
                        value = tag[len(namespace) + 1 :]
                        counts[value] = counts.get(value, 0) + 1
            return counts
        return rows[kw.get("offset", 0) :][: kw.get("limit", 1000)]

    def links(self, ids: Any, *, types: str, incoming: bool = False) -> list[Any]:
        if types == "related-to":
            return [
                SimpleNamespace(id=index, src=left, dst=right)
                for index, (src, rel, dst) in enumerate(self.edges)
                if rel == types
                for left, right in ((src, dst), (dst, src))
                if left in ids
            ]
        return [
            SimpleNamespace(
                id=index, src=dst if incoming else src, dst=src if incoming else dst
            )
            for index, (src, rel, dst) in enumerate(self.edges)
            if rel == types and (dst if incoming else src) in ids
        ]

    def tree(self, ids: list[int], *, down: bool, depth: int) -> list[TreeHop]:
        found: dict[int, TreeHop] = {}
        frontier = ids
        for level in range(depth + 1):
            current = [
                id
                for id in frontier
                if id in self.rows
                and self.rows[id].retired_at is None
                and id not in found
            ]
            for id in current:
                found[id] = TreeHop(id, level, self.rows[id].parent)
            frontier = (
                [r.id for r in self.rows.values() if r.parent in current]
                if down
                else [
                    parent
                    for id in current
                    if (parent := self.rows[id].parent) is not None
                ]
            )
        return list(found.values())

    def runs(self, conn: Any, where: jobapi.Where, **kw: Any) -> list[jobrun.Run]:
        assert conn is self.conn

        def matches(value: Any, wanted: Any) -> bool:
            return (
                wanted is None or value in wanted
                if isinstance(wanted, (list, tuple))
                else wanted is None or value == wanted
            )

        return [
            run
            for run in self.jobs
            if matches(run.job_type, where.job_type)
            and matches(run.parent, where.parent)
            and matches(run.executor, where.executor)
            and matches(run.state, where.states)
            and matches((run.wake or {}).get("kind"), where.wake_kind)
        ]

    def count(self, conn: Any, where: jobapi.Where, **kw: Any) -> list[jobapi.Count]:
        assert kw == {"by": ("parent",)}
        return [
            jobapi.Count((run.parent,), 1, None, None, None)
            for run in self.runs(conn, where)
        ]


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> Core:
    return Core(monkeypatch)


def _source_todo_projection(core: Core) -> list[tuple[Any, ...]]:
    return claim.source_todos(
        core.content,
        [2],
        build_tag="factory:build",
        hold_tags=["needs-spec", "factory:skip"],
        terminal_statuses=["done", "won't-do"],
        source_todo_key="source_todo",
        split_part_key="todo_split_part",
        terminal=BLOCKER_TERMINAL_STATUSES,
    )


def test_overlap_matches_old_plan_with_started_and_disjoint_builds(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core.rows.update(
        {
            1: _record(1, tags=["plan-root"]),
            2: _record(2, 1, text="Change src/module.py"),
            3: _record(3, 1, text="Change src/module.py"),
            4: _record(4, 1, text="Change src/other.py"),
        }
    )
    core.jobs = [
        _run(id=100, job_type="run_slice", parent=2, state="running"),
        _run(id=101, job_type="run_slice", parent=3),
        _run(id=102, job_type="run_slice", parent=4),
    ]
    shared = common._queued_build_plan(core.conn, None)
    assert shared[1] == {3, 4}
    assert shared[0] is not None and shared[0].roots == [1]
    native = common._build_overlap_details(core.conn, shared=shared)
    assert set(native) == {3} and native[3][0] == 2
    assert common.build_blocked_holds(core.conn, shared=shared) == {}
    # Compare the same plan and SQL-shaped inputs against the old claim reader.
    started = tick._started_slices(common._plan_reader(core.conn))
    inputs = tick._overlap_inputs(common._plan_reader(core.conn), [2, 3, 4])
    with monkeypatch.context() as old:
        old.setenv("PRECIS_JOB_RUN", "")
        old.setenv("PRECIS_CORE_KINDS", "")
        old.setattr(tick, "_started_slices", lambda store: started)
        old.setattr(tick, "_overlap_inputs", lambda store, ids: inputs)
        assert common._build_overlap_details(core.conn, shared=shared) == native
    core.conn.execute.assert_not_called()


def test_orphan_pending_land_does_not_hold_an_overlapping_core_build(
    core: Core,
) -> None:
    core.rows.update(
        {
            1: _record(1, tags=["plan-root"]),
            2: _record(
                2,
                1,
                text="Change src/module.py",
                tags=["STATUS:done"],
                data={"pending_land": {"head": "stale"}},
            ),
            3: _record(3, 1, text="Change src/module.py"),
        }
    )
    core.jobs = [_run(id=101, job_type="run_slice", parent=3)]
    assert common.build_overlap_holds(core.conn) == set()
    core.jobs.append(_run(id=100, job_type="run_slice", parent=2, state="succeeded"))
    assert common.build_overlap_holds(core.conn) == {3}


def test_ancestor_and_fallback_blockers_cross_retired_ancestors_and_cycles(
    core: Core,
) -> None:
    core.rows.update(
        {
            1: _record(1, 2),
            2: _record(2, 3, retired_at=NOW),
            3: _record(3),
            4: _record(4, tags=["STATUS:done"]),
            5: _record(5),
        }
    )
    core.edges = [(1, "blocked-by", 4), (3, "blocked-by", 5)]
    assert common._blocked_parents_sql(core.conn, [1]) == {1}
    assert [r.id for r in claim.ancestors(core.content, [1])[1]] == [1, 2, 3]
    core.rows[3] = replace(core.rows[3], parent=1)
    assert len(claim.ancestors(core.content, [1])[1]) == 3
    core.rows[5] = replace(core.rows[5], retired_at=NOW)
    assert common._blocked_parents_sql(core.conn, [1]) == set()
    assert common._blocked_parents_sql(core.conn, []) == set()


def test_source_gripe_uses_lowest_live_source_and_blocker_and_its_own_gate(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core.rows.update(
        {
            1: _record(1),
            2: _record(2, 1),
            3: _record(3, type="gripe"),
            4: _record(4, type="gripe"),
            5: _record(5),
            6: _record(6, tags=["STATUS:done"]),
        }
    )
    core.edges = [
        (1, "related-to", 4),
        (1, "related-to", 3),
        (3, "blocked-by", 6),
        (3, "blocked-by", 5),
        (4, "blocked-by", 5),
    ]
    assert claim.source_gripes(
        core.content, [2], terminal=BLOCKER_TERMINAL_STATUSES
    ) == [(2, 3, 5, "todo", "open")]
    held = common.source_gripe_holds(core.conn, [2])
    assert list(held) == [2] and "gr3" in held[2] and "(open)" in held[2]
    # related-to has no direction on core: a link stored from the gripe's
    # end holds too (the listed related-to difference).
    core.edges[1] = (3, "related-to", 1)
    assert list(common.source_gripe_holds(core.conn, [2])) == [2]
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo")
    with pytest.raises(RuntimeError, match="gripe core gate"):
        common.source_gripe_holds(core.conn, [2])
    core.edges = []
    assert common.source_gripe_holds(core.conn, [2]) == {}


@pytest.mark.parametrize(
    "change, expected",
    [
        ({"retired_at": NOW}, (True, None, True, None)),
        ({"tags": ["factory:build", "STATUS:done"]}, (False, "done", True, None)),
        ({"tags": []}, (False, None, False, None)),
        ({"tags": ["factory:build", "needs-spec"]}, (False, None, True, "needs-spec")),
        ({}, (False, None, True, None)),
    ],
)
def test_source_todo_projection_retains_status_tags_and_blockers(
    core: Core, change: dict[str, Any], expected: tuple[Any, ...]
) -> None:
    core.rows.update(
        {
            1: _record(1, data={"source_todo": "3"}, tags=["plan-root"]),
            2: _record(2, 1),
            3: _record(3, tags=["factory:build"]),
            5: _record(5),
        }
    )
    core.rows[3] = replace(core.rows[3], **change)
    core.edges = [(1, "related-to", 3), (3, "blocked-by", 5)]
    assert _source_todo_projection(core) == [(2, 3, *expected, 5, "todo", "open")]
    assert 2 in common.source_todo_holds(core.conn, [2], blockers_only=True)


@pytest.mark.parametrize(
    "status,retired,held",
    [("done", False, False), ("won't-do", False, True), ("done", True, True)],
)
def test_split_source_requires_a_live_done_predecessor(
    core: Core, status: str, retired: bool, held: bool
) -> None:
    core.rows.update(
        {
            1: _record(1, data={"source_todo": 3}, tags=["plan-root"]),
            2: _record(2, 1),
            3: _record(3, data={"todo_split_part": None}, tags=["factory:build"]),
            4: _record(
                4, tags=[f"STATUS:{status}"], retired_at=NOW if retired else None
            ),
        }
    )
    core.edges = [(1, "related-to", 3), (3, "blocked-by", 4)]
    assert bool(_source_todo_projection(core)[0][6]) is held
    assert (2 in common.source_todo_holds(core.conn, [2])) is held
    core.edges = [(3, "blocked-by", 4)]
    assert common.source_todo_holds(core.conn, [2]) == {}


def test_source_todo_requires_live_root_marker_valid_key_and_lowest_source(
    core: Core,
) -> None:
    core.rows.update(
        {
            1: _record(1, data={"source_todo": "3"}, tags=["plan-root"]),
            2: _record(2, 1, data={"source_todo": "4"}, tags=["plan-root"]),
            3: _record(3, tags=["factory:build"]),
            4: _record(4, tags=["factory:skip"]),
        }
    )
    core.edges = [(1, "related-to", 3), (2, "related-to", 4)]
    assert _source_todo_projection(core)[0][1] == 3
    core.rows[1] = replace(core.rows[1], tags=["plan-root", "STATUS:done"])
    assert _source_todo_projection(core)[0][1] == 4
    core.rows[2] = replace(core.rows[2], data={"source_todo": "invalid"})
    assert common.source_todo_holds(core.conn, [2]) == {}


def test_read_checks_pin_the_old_functions_and_new_answers(core: Core) -> None:
    core.rows.update({1: _record(1), 2: _record(2)})
    core.edges = [(1, "blocked-by", 2)]
    assert {c.name for c in check.CLAIM_READS} == {
        "tree.origins_with_nonterminal_ancestor_blockers",
        "tree.ancestor_source_gripe_blockers",
        "tree.ancestor_source_todo_holds",
    }
    inputs = check.Inputs(copied_at=NOW, open_todos=[1])
    for case in check.CLAIM_READS:
        assert check.CHECKS[case.name] is case
        calls = case.calls(inputs)
        assert calls
        for call in calls:
            case.new(core.content, call)
    assert check.CHECKS["tree.ancestor_ids_of"].new(core.content, {"ref_ids": [1]}) == [
        (1,)
    ]
    assert check.CHECKS["tree.origins_with_nonterminal_ancestor_blockers"].new(
        core.content, {"ref_ids": [1]}
    ) == [(1,)]


@pytest.mark.parametrize(
    "kind", ["job_event", "job_summary", "job_result", "job_failure_detail"]
)
def test_chunk_metadata_status_and_reservation_doors_are_native(
    core: Core, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    event, data, refund = Mock(), Mock(), Mock(return_value=None)
    monkeypatch.setattr(jobrun, "event", event)
    monkeypatch.setattr(jobrun, "data_put", data)
    monkeypatch.setattr(jobrun, "unreserve", refund)
    common.append_chunk(core.store, 100, kind, "text", conn=core.conn)
    assert event.call_args.args == (
        core.conn,
        100,
        kind.replace("_", ".", 1),
        jobapi.WORKER_ACTOR,
        {"text": "text"},
    )
    common.set_meta(core.conn, 100, custom="value")
    data.assert_called_once_with(core.conn, 100, {"custom": "value"})
    # job.run's own transitions refund; this door stays a no-op there.
    common.release_job_reservation(core.conn, 100)
    refund.assert_not_called()
    with pytest.raises(RuntimeError, match="explicit run_state"):
        common.set_status(core.store, 100, "running", conn=core.conn)
    with pytest.raises(RuntimeError, match="no job.run event"):
        common.append_chunk(core.store, 100, "unmapped", "text", conn=core.conn)
    with pytest.raises(ValueError, match="owned by jobrun"):
        common.set_meta(core.conn, 100, lease_until="later")


def test_failure_gripe_rollback_and_poison_tag_use_the_right_layout(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobrun, "event", Mock())
    metadata = Mock()
    monkeypatch.setattr(jobrun, "data_put", metadata)
    monkeypatch.setattr(run_state, "finish", Mock(return_value=True))
    monkeypatch.setattr(job_bubble, "bubble_job_failure", Mock())
    common.record_failure(core.store, 100, "failure", gripe_rollback=3, conn=core.conn)
    core.content.tag.assert_called_once_with(3, add=["STATUS:open"])
    assert common.poison_guard(
        core.store, core.conn, 100, {"attempts": common.MAX_ATTEMPTS}
    )
    assert any(
        c.args == (core.conn, 100, {"open_tag": "infra:child-killed"})
        for c in metadata.call_args_list
    )
    core.store.add_tag.assert_not_called()


def test_lane_wake_requeues_only_a_matching_future_waiter(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked, woken = Mock(), Mock(return_value=True)
    monkeypatch.setattr(jobrun, "data_put", marked)
    monkeypatch.setattr(jobrun, "wake", woken)
    wake: dict[str, Any] = {
        "kind": "at_time",
        "payload": {
            "ts": int((NOW + timedelta(hours=1)).timestamp()),
            "why": lanes.LANE_PARK_WHY + "full",
        },
    }
    waiter = _run(
        id=100,
        job_type="run_slice",
        state="waiting_time",
        wake=wake,
        data={"lane_wait": ["sample"]},
    )
    core.jobs = [waiter]
    assert lanes.wake_lane_waiter(core.conn, "other", now=NOW) is None
    woken.assert_not_called()
    assert lanes.wake_lane_waiter(core.conn, "sample", now=NOW) == 100
    marked.assert_called_once_with(core.conn, 100, {"lane_woken": True})
    woken.assert_called_once_with(core.conn, 100)
    woken.reset_mock()
    core.jobs = [
        replace(
            waiter,
            wake={**wake, "payload": {**wake["payload"], "ts": int(NOW.timestamp())}},
        )
    ]
    assert lanes.wake_lane_waiter(core.conn, "sample", now=NOW) is None
    woken.assert_not_called()


def test_native_finish_refuses_lane_wake_inside_its_savepoint(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder = jobrun.Holder("sample", "worker", "boot")
    run = _run(
        id=100,
        job_type="run_slice",
        state="running",
        claimed_by=holder,
        data={"lane": "sample"},
    )
    monkeypatch.setattr(jobrun, "hold", lambda conn, id: run)
    monkeypatch.setattr(jobrun, "get", lambda conn, id: run)
    finish = Mock(return_value=True)
    monkeypatch.setattr(jobrun, "finish", finish)
    usage = Mock()
    monkeypatch.setattr(state_runs.job_footprint, "take", usage)
    refund = Mock()
    monkeypatch.setattr(jobrun, "unreserve", refund)
    monkeypatch.setattr(
        lanes,
        "wake_lane_waiter",
        Mock(side_effect=RuntimeError("timer writer unavailable")),
    )
    with pytest.raises(RuntimeError, match="timer writer"):
        state_runs.finish(core.conn, 100, holder, "succeeded")
    refund.assert_not_called()
    finish.assert_not_called()
    usage.assert_not_called()
    assert core.conn.transaction.called


def test_claim_callback_is_lazy_and_combines_overlap_and_blocker_holds(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(common, "installed_job_types", lambda: [])
    monkeypatch.setattr(common, "_note_uninstalled_job_types", Mock())
    monkeypatch.setattr(common, "job_type_running_caps", lambda conn: {})
    monkeypatch.setattr(common, "executor_lane_limits", lambda *a, **kw: (None, {}))
    monkeypatch.setattr(common, "claim_class_rank_enabled", lambda: False)
    monkeypatch.setattr(common, "_running_by_type", lambda *a: {})
    monkeypatch.setattr(common, "_run_claim_policy", Mock())
    monkeypatch.setattr(jobrun, "runs", core.runs)
    monkeypatch.setattr(
        "precis.workers.run_state._holder",
        lambda: jobrun.Holder("sample", "worker", "boot"),
    )
    shared = (object(), {1, 2, 3})
    load = Mock(return_value=shared)
    monkeypatch.setattr(common, "_queued_build_plan", load)
    overlap = Mock(return_value={1: (3, frozenset())})
    blocked = Mock(return_value={2: "blocked"})
    monkeypatch.setattr(common, "_build_overlap_details", overlap)
    monkeypatch.setattr(common, "build_blocked_holds", blocked)

    def claim_pass(conn: Any, **kw: Any) -> Any:
        assert conn is core.conn
        load.assert_not_called()
        assert kw["build_holds"]() == {1: 3, 2: None}
        overlap.assert_called_once_with(conn, shared=shared)
        blocked.assert_called_once_with(conn, shared=shared)
        return pass_runs.Passed([], [], 0, ())

    monkeypatch.setattr(pass_runs, "claim_for_pass", claim_pass)
    assert (
        common.claim_executor_jobs(
            core.conn, executor="job_inproc", limit=1, reserve_host_id="sample"
        )
        == []
    )


def test_admission_reads_holds_after_overlap_lock_on_the_claim_connection(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("_service_pinned_hosts", "_advertised_by_host"):
        monkeypatch.setattr(claim_gates, name, lambda conn: {})
    monkeypatch.setattr(claim_gates, "_mem_pressured_hosts", lambda conn: set())
    monkeypatch.setattr(claim_gates, "_placement_ok", lambda *a: True)
    monkeypatch.setattr("precis.workers.slice_host_health.blocked", lambda *a: False)
    monkeypatch.setattr("precis.workers.admission.launch_fits", lambda *a: True)
    monkeypatch.setattr(
        "precis.workers.job_types.run_slice.work_footprint", lambda *a: object()
    )
    steps: list[str] = []

    def serialize(conn: Any, name: str, **kw: Any) -> bool:
        assert conn is core.conn and name == "factory:build-overlap"
        steps.append("locked")
        return True

    def held() -> dict[int, int | None]:
        assert steps == ["locked"]
        steps.append("read")
        return {3: None}

    monkeypatch.setattr(claim_gates, "serialize", serialize)
    gates = claim_gates.Gates(
        core.conn,
        executor="sample",
        host="sample",
        check_requires=False,
        build_holds=held,
        predicted_rss=lambda *a: None,
        now=NOW,
    )
    assert gates.admit(_run(job_type="run_slice", parent=3), False) is None
    assert gates.admit(_run(job_type="run_slice", parent=4), False) == Admission()
    assert steps == ["locked", "read", "locked"]
    assert gates.admit(_run(job_type="run_slice", parent=3), True) == Admission()


def test_core_pause_parent_gap_and_snapshot_see_plain_failed_child(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("precis.content.bind", lambda conn, **kw: core.reader(conn))
    core.rows.update(
        {
            1: _record(1, tags=["child-failed", "waiting-for:sample"]),
            2: _record(2, tags=["halt", "STATUS:done"]),
            3: _record(3, retired_at=NOW, tags=["halt"]),
        }
    )
    core.jobs = [
        _run(
            id=100,
            executor="ssh_node",
            parent=1,
            data={"serves_parent_wait": "waiting-for:sample"},
        ),
        _run(id=101, executor="ssh_node", parent=2),
        _run(id=102, executor="ssh_node", parent=3),
    ]
    # tags_of is already a core reader; provide its typed tagging shape.
    monkeypatch.setattr(
        "mcp_dispatch_pg.read.tags_of",
        lambda conn, **kw: [
            SimpleNamespace(record=r.id, value=name, expires_at=None)
            for r in core.rows.values()
            for name in r.tags
        ],
    )
    with claim_pause.run_snapshot(core.conn, core.jobs):
        assert claim_pause.paused_records(core.conn, core.jobs) == set()
        assert claim_pause.paused_parents(core.conn, core.jobs) == {100}
    assert common.parent_pause_gaps(core.conn) == {100: frozenset({"child-failed"})}


def test_native_failure_bubble_reads_and_writes_only_core_parent(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _record(1)
    core.rows[1] = parent
    run = _run(id=100, parent=1)
    monkeypatch.setattr(jobapi, "get", lambda conn, id: run)
    monkeypatch.setattr("precis.content.bind", lambda conn, **kw: core.reader(conn))
    job_bubble.bubble_job_failure(core.store, run.id, conn=core.conn)
    core.content.tag.assert_called_once_with(1, add=["child-failed"])
    core.store.get_ref.assert_not_called()
    core.store.tags_for.assert_not_called()
    core.store.stamp_ref_meta.assert_not_called()
    core.store.append_event.assert_not_called()


def test_submit_park_poll_and_yield_stay_on_run_doors(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _run(id=100, state="running", data={"submit_attempt": "sample"})
    monkeypatch.setattr(jobapi, "hold", lambda conn, id: run)
    monkeypatch.setattr(jobapi, "get", lambda conn, id: run)
    event, data, pin = Mock(), Mock(), Mock()
    monkeypatch.setattr(jobrun, "event", event)
    monkeypatch.setattr(jobrun, "data_put", data)
    monkeypatch.setattr(jobrun, "pin", pin)
    park = Mock(return_value=True)
    monkeypatch.setattr(run_state, "park", park)
    at = NOW + timedelta(hours=1)
    assert common.park_job_until(
        core.store,
        core.conn,
        100,
        at,
        "pause",
        submit_attempt="sample",
        temporary_submit_pin=True,
    )
    assert park.call_args.kwargs["wake"]["payload"]["ts"] == int(at.timestamp())
    assert any(
        c.args[2].get("submit_attempt", "kept") is None for c in data.call_args_list
    )
    pin.assert_called_once()
    holder = jobrun.Holder("sample", "worker", "boot")
    monkeypatch.setattr(run_state, "_holder", lambda: holder)
    renew = Mock(return_value=True)
    monkeypatch.setattr(jobrun, "renew", renew)
    assert common.renew_lease_if_mine(core.conn, 100, {}, 60)
    renew.assert_called_once_with(core.conn, 100, holder, timedelta(seconds=60))
    assert common.current_status(core.conn, 100) == "running"
    assert common.is_cancel_requested(core.conn, 100) is False
    give_back = Mock(return_value=True)
    monkeypatch.setattr(run_state, "give_back", give_back)
    common.yield_claim(core.store, 100)
    give_back.assert_called_once_with(core.store, 100, conn=core.conn)


def test_native_finish_results_refund_close_and_cancel_avoid_store_content(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder = jobrun.Holder("sample", "worker", "boot")
    run = _run(
        id=100,
        job_type="run_slice",
        state="running",
        claimed_by=holder,
        data={"lane": "sample"},
    )
    monkeypatch.setattr(jobrun, "hold", lambda conn, id: run)
    monkeypatch.setattr(jobrun, "get", lambda conn, id: replace(run, state="succeeded"))
    result = Mock()
    finish = Mock(return_value=True)
    monkeypatch.setattr(jobrun, "result", result)
    monkeypatch.setattr(jobrun, "finish", finish)
    monkeypatch.setattr(jobrun, "close", Mock(return_value=True))
    monkeypatch.setattr(jobrun, "cancel", Mock(return_value="cancelled"))
    monkeypatch.setattr(
        jobrun, "unreserve", Mock(return_value={"host": "sample", "slots": {"gpu": 1}})
    )
    release = Mock()
    monkeypatch.setattr(state_runs, "release_resource_slots", release)
    monkeypatch.setattr(state_runs.job_footprint, "take", lambda id: {"cpu_s": 2})
    ended = state_runs.finish(
        core.conn,
        100,
        holder,
        "succeeded",
        results=[{"type": "job_result", "text": "result"}],
    )
    assert ended is not None and ended.state == "succeeded"
    result.assert_called_once_with(
        core.conn,
        100,
        holder,
        actor=jobapi.WORKER_ACTOR,
        type="job_result",
        text="result",
    )
    assert finish.call_args.args[-1] == {"cpu_s": 2}
    assert state_runs.close(core.conn, 100, "failed") is not None
    assert state_runs.cancel(core.conn, 100) == "cancelled"
    assert release.call_count == 3
    release.assert_called_with(core.conn, "sample", {"gpu": 1})
    core.conn.execute.assert_not_called()


@pytest.mark.parametrize("second", [False, True])
def test_memory_kill_native_requeue_and_triage_have_no_old_store_doors(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
    second: bool,
) -> None:
    from precis.utils.container_limits import KILLED_FOR_MEMORY
    from precis.workers import _mint

    run = _run(
        id=100,
        state="running",
        data={"outcome": KILLED_FOR_MEMORY, "killed_memory": [{}] if second else []},
    )
    monkeypatch.setattr(jobapi, "hold", lambda conn, id: run)
    monkeypatch.setattr(jobrun, "rss_p95", lambda *a: None)
    monkeypatch.setattr(jobrun, "data_put", Mock())
    monkeypatch.setattr(jobrun, "handle_close", Mock())
    monkeypatch.setattr(jobrun, "event", Mock())
    monkeypatch.setattr(common.job_footprint, "take", lambda id: {})
    give_back = Mock(return_value=True)
    park = Mock(return_value=True)
    mint = Mock()
    monkeypatch.setattr(run_state, "give_back", give_back)
    monkeypatch.setattr(run_state, "park", park)
    monkeypatch.setattr(_mint, "mint_job_once", mint)
    assert common.handle_memory_kill(core.store, 100, cap_mb=10, conn=core.conn)
    if second:
        park.assert_called_once_with(core.store, 100, common.PARKED, conn=core.conn)
        assert mint.call_args.kwargs["parent_id"] is None
        assert mint.call_args.kwargs["job_type"] == "memory_triage"
        give_back.assert_not_called()
    else:
        give_back.assert_called_once_with(core.store, 100, conn=core.conn)
        park.assert_not_called()
        mint.assert_not_called()


def test_both_gates_off_keep_old_claim_readers_and_source_reasons(
    core: Core,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "")
    monkeypatch.setenv("PRECIS_JOB_RUN", "")
    for name in ("ancestors", "blocked_origins", "source_gripes", "source_todos"):
        monkeypatch.setattr(
            claim, name, Mock(side_effect=AssertionError("core reader with gates off"))
        )
    monkeypatch.setattr(
        common.todorow_tree, "ancestor_ids_of", lambda *a, **kw: [(1,), (2,)]
    )
    monkeypatch.setattr(
        common.todorow_tree,
        "origins_with_nonterminal_ancestor_blockers",
        lambda *a, **kw: [(2,)],
    )
    monkeypatch.setattr(
        common.todorow_tree,
        "ancestor_source_gripe_blockers",
        lambda *a, **kw: [(2, 3, 5, "todo", "open")],
    )
    monkeypatch.setattr(
        common.todorow_tree,
        "ancestor_source_todo_holds",
        lambda *a, **kw: [(2, 3, False, None, True, None, 5, "todo", "open")],
    )
    assert common._blocked_parents_sql(core.conn, [2]) == {2}
    assert common.source_gripe_holds(core.conn, [2]) == {
        2: "source gripe gr3 is blocked-by td5 (open)"
    }
    assert common.source_todo_holds(core.conn, [2]) == {
        2: "source todo td3 is blocked-by td5 (open)"
    }
    monkeypatch.setattr(tick, "_candidate_roots", lambda conn: [1])
    loaded = object()

    def load(store: Any, roots: list[int]) -> Any:
        assert roots == [1]
        with store.pool.connection() as conn:
            assert conn is core.conn
        return loaded

    monkeypatch.setattr(tick, "_load", load)
    assert common._queued_build_plan(core.conn, [2]) == (loaded, {2})
