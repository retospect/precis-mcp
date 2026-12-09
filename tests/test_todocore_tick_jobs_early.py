"""The tick's root sweeps and brief reads use core with the old store poisoned."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from precis.plans import todo_chain
from precis.todocore import plan as core_plan
from precis.todocore import read
from precis.workers import release_test_fixes
from precis.workers.job_types import plan_dispatch as tick
from tests import test_todocore_tick_writes as tick_writes

tick_core = tick_writes.tick_core


def _tree(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def tree(ids: list[int], *, down: bool = False, depth: int) -> list[Any]:
        frontier = list(ids)
        hops: list[Any] = []
        for level in range(depth + 1):
            hops.extend(SimpleNamespace(id=id, depth=level) for id in frontier)
            frontier = (
                [row.id for row in env.rows.values() if row.parent in frontier]
                if down
                else [
                    env.rows[id].parent
                    for id in frontier
                    if id in env.rows and env.rows[id].parent is not None
                ]
            )
        return hops

    monkeypatch.setattr(env.core, "tree", tree)


def test_dead_root_candidates_descendants_and_busy_parents(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    root = env.core.put("todo", tags=["plan-root", "STATUS:done"])
    child = env.core.put("todo", parent=root.id, tags=["STATUS:open"])
    nested = env.core.put("todo", parent=child.id, tags=["plan-root", "STATUS:done"])
    leaf = env.core.put("todo", parent=nested.id)
    retired = env.core.put("todo", parent=root.id)
    retired.retired_at = env.now
    _tree(env, monkeypatch)
    # The fixture tree has no live-row filter; Content would omit retired rows.
    del env.rows[retired.id]
    assert tick._dead_root_orphans(env.store, {nested.id}) == [
        (child.id, root.id, "open"),
        (leaf.id, root.id, "open"),
    ]
    runs = Mock(
        return_value=[
            SimpleNamespace(parent=child.id, state="running"),
            SimpleNamespace(parent=leaf.id, state="succeeded"),
        ]
    )
    monkeypatch.setattr(tick.jobapi, "runs", runs)
    assert tick._live_job_parents(env.store, [child.id, leaf.id]) == {child.id}
    assert runs.call_args.args[1].parent == [child.id, leaf.id]


def test_descendant_walk_keeps_the_old_twenty_five_edge_limit(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    root = env.core.put("todo", tags=["plan-root"])
    parent = root
    for _ in range(26):
        parent = env.core.put("todo", parent=parent.id)
    _tree(env, monkeypatch)
    descendants = core_plan.descendants_with_root_status(env.core, [root.id])
    assert len(descendants) == 25
    assert parent.id not in {id for id, _root, _status in descendants}


def test_root_lookup_uses_the_highest_live_marker(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    root = env.core.put("todo", tags=["plan-root"])
    nested = env.core.put("todo", parent=root.id, data={"auto_close": True})
    child = env.core.put("todo", parent=nested.id)
    _tree(env, monkeypatch)
    assert tick._plan_root_of(env.store, child.id) == root.id
    root.tags.append("STATUS:done")
    assert tick._plan_root_of(env.store, child.id) == nested.id


def test_unloaded_dead_root_victim_reads_core_gate_meta(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    root = env.core.put("todo", tags=["plan-root", "STATUS:done"])
    child = env.core.put("todo", parent=root.id, data={"gate": {"kind": "answer"}})
    _tree(env, monkeypatch)
    monkeypatch.setattr(tick.jobapi, "runs", lambda *args, **kwargs: [])
    closed = Mock(return_value=True)
    monkeypatch.setattr(tick, "_close_node_status", closed)
    tick._step_dead_roots(
        env.store,
        tick._Plan([], {}, {}),
        tick._Writer(env.store, False),
        tick.PassResult(dry_run=False),
    )
    node = closed.call_args.args[2]
    assert node.id == child.id and node.meta == child.data


def test_brief_source_and_chunk_reads_never_use_the_old_store(tick_core: Any) -> None:
    env = tick_core
    source = env.core.put(
        "todo",
        text="Task body",
        data={todo_chain.SPLIT_PART_KEY: {"index": 1, "source": 3}},
    )
    source.edited_at = env.now
    comment = env.core.put("todo_comment", under=source.id, text="brief: Build it.")
    chunks = tick._todo_chunks(env.store, source.id)
    assert [(chunk.id, chunk.text) for chunk in chunks] == [
        (source.id, "Task body"),
        (comment.id, "brief: Build it."),
    ]
    assert todo_chain.source_updated_at(env.store, source.id) == env.now.strftime(
        todo_chain._STAMP_FORMAT
    )
    split = todo_chain.Split(parts=())
    refusal = tick._refuse_split(env.store, source.id, split)
    assert refusal is not None and "never split again" in refusal.why


def test_legacy_identity_recovery_refuses_only_when_there_is_a_candidate(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    writer = tick._Writer(env.store, False)
    plan = tick._Plan([], {}, {})
    result = tick.PassResult(dry_run=False)
    _tree(env, monkeypatch)
    tick._restore_settled_dead_chains(plan, writer, result)
    root = env.core.put("todo", tags=["plan-root", "STATUS:done"])
    child = env.core.put("todo", parent=root.id, tags=["STATUS:won't-do"])
    tick._restore_settled_dead_chains(plan, writer, result)
    env.core.put(
        "todo_comment", under=child.id, text="plan_dispatch: review target closed"
    )
    with pytest.raises(RuntimeError, match="legacy STATUS write identity"):
        tick._restore_settled_dead_chains(plan, writer, result)
    with pytest.raises(RuntimeError, match="legacy STATUS write identity"):
        tick._status_row(env.connection, child.id)
    monkeypatch.setattr(tick.jobapi, "on_run", lambda: False)
    with pytest.raises(RuntimeError, match="core todos need job.run"):
        tick._stamp_review_signal(env.store, [2], "FIX", 3)


def test_release_test_ownership_reads_core_reservations_and_receipts(
    tick_core: Any,
) -> None:
    env = tick_core
    signatures = ["ci:check.yml:tests/test_widget.py::test_case"]
    root = env.core.put(
        "todo",
        tags=["release-pass", "STATUS:done"],
        data={
            "release": {"rN": "r1"},
            release_test_fixes.TESTS_KEY: {"rN": "r1", "signatures": signatures},
            release_test_fixes.CARRIED_KEY: {
                "rN": "r1",
                "signatures": signatures,
                "head": "abc1234",
                "green_at": env.now.isoformat(),
            },
        },
    )
    state = release_test_fixes.ownership(env.store)
    assert not state.pending_all and not state.pending
    assert state.carried[signatures[0]].head == "abc1234"
    assert core_plan.release_test_ownership(
        env.core, release_test_fixes.TESTS_KEY, release_test_fixes.CARRIED_KEY
    ) == [
        (
            root.data["release"],
            root.data[release_test_fixes.TESTS_KEY],
            root.data[release_test_fixes.CARRIED_KEY],
            "done",
        )
    ]


def test_nightly_gripe_reports_use_gripe_gate_and_comment_times(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    env = tick_core
    root = env.core.put("todo", tags=["plan-root"])
    gripe = env.core.put(
        "gripe",
        data={
            "ci": {
                "wf": "nightly",
                "sig": "ci:check.yml:tests/test_widget.py::test_case",
            },
            "filed_by": {"principal": "worker:ci_watch"},
        },
    )
    seen = env.core.put("gripe_comment", under=gripe.id, text="seen again: still red")
    seen.created_at = env.now + timedelta(hours=1)
    env.core.links.return_value = [SimpleNamespace(dst=gripe.id)]
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "gripe")
    assert release_test_fixes._gripes(env.store, root=root.id) == [
        (gripe.id, gripe.data["ci"]["sig"], seen.created_at)
    ]
    env.core.links.return_value.append(SimpleNamespace(dst=root.id))
    assert release_test_fixes._gripes(env.store, root=root.id) == []
    gripe.tags.append("hold:no-autoclose")
    assert release_test_fixes._gripes(env.store) == []


def test_review_signals_merge_under_the_run_lock(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis import jobrun

    env = tick_core
    original = {"land": {"result": "landed"}, "review": {"verdict": "FIX"}}
    run = SimpleNamespace(data={"build_signal": original, "unrelated": True})
    held = Mock(return_value=run)
    written = Mock(return_value=True)
    monkeypatch.setattr(tick.jobapi, "on_run", lambda: True)
    monkeypatch.setattr(tick.jobapi, "hold", held)
    monkeypatch.setattr(jobrun, "data_put", written)
    tick._stamp_review_signal(env.store, [7], "LAND", 8)
    held.assert_called_once_with(env.connection, 7)
    connection, id, patch = written.call_args.args
    assert connection is env.connection and id == 7
    signal = patch["build_signal"]
    assert signal["land"] == original["land"]
    assert signal["review"]["verdict"] == "LAND"
    assert signal["review"]["job"] == 8
    assert signal["review"]["at"].endswith("Z")
    assert original["review"] == {"verdict": "FIX"}


def test_core_briefs_keep_fractional_positions_and_ignore_old_hidden_ordinals(
    tick_core: Any,
) -> None:
    env = tick_core
    todo = env.core.put("todo")
    first = env.core.put("todo_comment", under=todo.id, text="brief: first")
    second = env.core.put("todo_comment", under=todo.id, text="brief: second")
    first.pos, second.pos = 1.1, 1.2
    node = tick_writes._node(todo.id)
    node.meta[tick._HIDDEN_META_KEY] = [1]
    selected = tick._newest_brief_chunk(node, tick._todo_chunks(env.store, todo.id))
    assert selected is not None and selected.id == second.id


def test_plan_gripe_read_is_gripe_gated(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    root = env.core.put("todo")
    first = env.core.put("gripe")
    later = env.core.put("gripe")
    gone = env.core.put("gripe")
    gone.retired_at = env.now
    env.core.links.return_value = [
        SimpleNamespace(dst=id) for id in (later.id, gone.id, first.id)
    ]
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "gripe")
    assert tick._plan_gripe(env.store, root.id) == first.id


def test_core_release_page_goes_through_queue_ops_and_never_fails_the_mint(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """queue_ops_message picks the spool on a copied database, so the page
    calls it on core too; a failed push is logged, never raised."""
    env = tick_core
    node = tick_writes._node(1)
    queue = Mock(return_value=True)
    monkeypatch.setattr(tick.alerts, "queue_ops_message", queue)
    monkeypatch.setattr(tick.alerts, "_ops_alert_target", lambda: "configured")
    tick._page_release_hold(env.store, node, 2, "waiting", "release")
    assert queue.call_count == 1
    assert queue.call_args.kwargs["reason"] == "release-hold coordinator-ask td2"
    queue.side_effect = RuntimeError("spool down")
    tick._page_release_hold(env.store, node, 2, "waiting", "release")


@pytest.mark.parametrize(
    ("attempt", "reviewer", "expected"),
    [(None, False, "release/r3"), (1, False, "release/r2"), (None, True, "release/r2")],
)
def test_core_land_target_uses_live_reviewer_and_attempt_state(
    tick_core: Any,
    monkeypatch: pytest.MonkeyPatch,
    attempt: int | None,
    reviewer: bool,
    expected: str,
) -> None:
    from precis.workers.job_types import run_slice

    env = tick_core
    row = env.core.put(
        "todo",
        text="Build the task.",
        data={"generate": {"role": "reviewer"}} if reviewer else {},
    )
    if attempt is not None:
        row.state[read.ATTEMPT_KEY] = attempt
    first = env.core.put(
        "todo_comment", under=row.id, text="brief:\nland target: release/r2"
    )
    newest = env.core.put(
        "todo_comment",
        under=row.id,
        text="handoff: review: FIX\nland target: release/r3",
    )
    first.pos, newest.pos = 1.1, 1.2
    monkeypatch.setattr(
        run_slice,
        "_brief_parts",
        Mock(side_effect=AssertionError("old brief read")),
    )
    # Snapshot metadata intentionally differs: the old brief helper read live
    # reviewer metadata rather than trusting the tick's earlier snapshot.
    assert tick._node_land_target(env.store, tick_writes._node(row.id)) == expected


def test_open_release_pass_uses_core_status_and_oldest_id(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.job_types import release_poll

    env = tick_core
    old_lookup = Mock(side_effect=AssertionError("old release pass SQL"))
    monkeypatch.setattr(release_poll, "_open_pass_id", old_lookup)
    assert tick._open_release_pass(env.store) is None
    env.core.put("todo", tags=["release-pass", "STATUS:done"])
    oldest = env.core.put("todo", tags=["release-pass"])
    newer = env.core.put("todo", tags=["release-pass", "STATUS:doing"])
    assert tick._open_release_pass(env.store) == oldest.id
    oldest.tags.append("STATUS:won't-do")
    assert tick._open_release_pass(env.store) == newer.id
    env.core.find.assert_called_with(
        types="todo", limit=1000, offset=0, tags=["release-pass"]
    )
    old_lookup.assert_not_called()


def test_open_release_pass_keeps_legacy_delegate_when_gate_is_off(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.job_types import release_poll

    env = tick_core
    old_lookup = Mock(return_value=4)
    monkeypatch.setattr(release_poll, "_open_pass_id", old_lookup)
    monkeypatch.setattr(read, "on_core", lambda kind: False)
    assert tick._open_release_pass(env.store) == 4
    old_lookup.assert_called_once_with(env.store)
    env.core.find.assert_not_called()
