"""Late tick readers and refusals keep core passes off old content tables."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from precis import jobapi
from precis.plans import lane_breaker, lanes
from precis.todocore import plan as core_plan
from precis.todocore import read
from precis.todocore import tick as core_tick
from precis.workers import factory_rescue
from precis.workers.job_types import plan_dispatch as tick
from tests.test_todocore_tick_writes import _node, tick_core

__all__ = ["tick_core"]


def _find(env: Any, **kwargs: Any) -> Any:
    rows = [
        row
        for row in env.rows.values()
        if row.type == kwargs.get("types")
        and ("parent" not in kwargs or row.parent == kwargs["parent"])
        and ("under" not in kwargs or row.root == kwargs["under"])
        and (row.retired_at is None or kwargs.get("retired"))
    ]
    if "count" in kwargs:
        namespace = kwargs["count"]
        counts: dict[str, int] = {}
        for row in rows:
            for tag in row.tags:
                if tag.startswith(namespace + ":"):
                    value = tag[len(namespace) + 1 :]
                    counts[value] = counts.get(value, 0) + 1
        return counts
    if kwargs.get("tags"):
        rows = [row for row in rows if set(kwargs["tags"]) <= set(row.tags)]
    offset = kwargs.get("offset", 0)
    return rows[offset : offset + kwargs.get("limit", 1000)]


def _run(id: int, parent: int, kind: str, state: str, env: Any, **data: Any) -> Any:
    return SimpleNamespace(
        id=id,
        parent=parent,
        job_type=kind,
        state=state,
        share_key=data.pop("lane", None),
        params=data.pop("params", {}),
        data=data,
        executor="worker",
        requires=[],
        idem_key=None,
        origin="factory",
        started_at=None,
        finished_at=None,
        created_at=env.now,
    )


def test_root_band_body_and_judge_read_core(tick_core: Any) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    row = env.core.put("todo", text="A useful brief.", data={"claim_band": "release"})
    judge = env.core.put("todo", data={"judges": {"job": "23"}})
    assert tick._root_claim_band(env.store, row.id) == "release"
    assert tick._root_claim_band(env.store, 123) is None
    assert tick._mint_has_body(env.store, row.id)
    assert not tick._mint_has_body(env.store, judge.id)
    assert tick._judge_pending(env.store, 23)
    assert not tick._judge_pending(env.store, 24)


def test_overlap_input_reader_uses_core_body_comments_and_attempt_state(
    tick_core: Any,
) -> None:
    env = tick_core
    row = env.core.put(
        "todo",
        text="File set: src/widget.py",
        data={"branch_files": ["src/other.py"], "land_target": "topic"},
    )
    row.state[read.ATTEMPT_KEY] = 3
    comment = env.core.put("todo_comment", under=row.id, text="brief: fix it")
    comment.retired_at = env.now
    rows = core_tick.overlap_inputs(
        env.core,
        [row.id],
        target_key="land_target",
        branch_files_key="branch_files",
        body_kind="todo_body",
        comment_kind="todo_comment",
    )
    assert rows == [
        (row.id, "topic", ["attempt:3"], ["src/other.py"], 0, "todo_body", row.text),
        (
            row.id,
            "topic",
            ["attempt:3"],
            ["src/other.py"],
            comment.pos,
            "todo_comment",
            comment.text,
        ),
    ]
    inputs = tick._overlap_inputs(env.store, [row.id])
    assert inputs[row.id][0] == frozenset({"widget.py", "other.py"})
    # A gripe's text is a gripe_body, which the old reader never selected.
    gripe = env.core.put("gripe", text="paper not found")
    assert core_tick.overlap_inputs(
        env.core,
        [gripe.id],
        target_key="land_target",
        branch_files_key="branch_files",
        body_kind="todo_body",
        comment_kind="todo_comment",
    ) == [(gripe.id, None, [], None, None, None, None)]


def test_tagged_descendants_use_parent_position_and_time(tick_core: Any) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    root = env.core.put("todo", tags=["waiting-for:mint"])
    child = env.core.put("todo", parent=root.id, tags=["waiting-for:mint"])
    env.core.put("todo", tags=["waiting-for:mint"])
    assert core_tick.tagged_descendants_created_since(
        env.core, root.id, env.now, "waiting-for:mint"
    ) == [(root.id,), (child.id,)]
    child.retired_at = env.now
    assert core_tick.tagged_descendants_created_since(
        env.core, root.id, env.now, "waiting-for:mint"
    ) == [(root.id,)]


def test_started_build_reader_uses_jobapi_and_core(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    row = env.core.put(
        "todo", data={"branch_files": ["src/widget.py"], "branch_files_head": "abc"}
    )
    run = _run(21, row.id, "run_slice", "running", env)
    runs = Mock(return_value=[run])
    monkeypatch.setattr(jobapi, "runs", runs)
    monkeypatch.setattr(tick, "_overlap_hold_max_runs", lambda store: 0)
    monkeypatch.setattr(core_plan, "repo_tags", lambda content, ids: [])
    started = tick._started_slices(env.store)
    assert started is not None and started[row.id].state == "building"
    assert started[row.id].branch_files == ("src/widget.py",)
    assert started[row.id].branch_files_current is False
    runs.assert_called_once_with(
        env.connection, jobapi.Where(job_type=["run_slice", "land_slice"])
    )


def test_started_build_dead_land_is_scoped_to_pending_head(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    row = env.core.put("todo", data={"pending_land": {"head": "current"}})
    job = _run(21, row.id, "land_slice", "failed", env, params={"head": "old"})
    built = _run(20, row.id, "run_slice", "succeeded", env)
    monkeypatch.setattr(jobapi, "runs", lambda *args, **kwargs: [built, job])
    kwargs: dict[str, Any] = {
        "branch_files_key": "branch_files",
        "branch_head_key": "branch_files_head",
        "attempt_free_key": "attempt_free",
        "ruling_statuses": set(),
    }
    assert core_tick.started_slices(env.core, env.connection, **kwargs)[0][2] is True
    job.params["head"] = "current"
    assert core_tick.started_slices(env.core, env.connection, **kwargs) == []


def test_started_build_pending_land_without_run_history_holds_nothing(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    row = env.core.put("todo", data={"pending_land": {"head": "stale"}})
    kwargs: dict[str, Any] = {
        "branch_files_key": "branch_files",
        "branch_head_key": "branch_files_head",
        "attempt_free_key": "attempt_free",
        "ruling_statuses": set(),
    }
    monkeypatch.setattr(jobapi, "runs", lambda *args, **kwargs: [])
    assert core_tick.started_slices(env.core, env.connection, **kwargs) == []
    built = _run(20, row.id, "run_slice", "succeeded", env)
    monkeypatch.setattr(jobapi, "runs", lambda *args, **kwargs: [built])
    assert core_tick.started_slices(env.core, env.connection, **kwargs)[0][2] is True


def test_started_build_hand_land_without_run_history_holds_within_its_bound(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    env.core.put(
        "todo",
        data={"pending_land": {"head": "tip"}, "hand_land": True},
    )
    kwargs: dict[str, Any] = {
        "branch_files_key": "branch_files",
        "branch_head_key": "branch_files_head",
        "attempt_free_key": "attempt_free",
        "ruling_statuses": set(),
        "now": env.now,
    }
    monkeypatch.setattr(jobapi, "runs", lambda *args, **kwargs: [])
    rows = core_tick.started_slices(env.core, env.connection, **kwargs)
    assert len(rows) == 1 and rows[0][2] is True
    kwargs["now"] = env.now + core_tick.HAND_LAND_HOLD_MAX_AGE + timedelta(seconds=1)
    assert core_tick.started_slices(env.core, env.connection, **kwargs) == []


def test_rescued_ids_and_repo_tags_use_core(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    root = env.core.put("todo", tags=["rescue:builder", "repo:sample"])
    child = env.core.put("todo", parent=root.id)
    monkeypatch.setattr(
        core_plan,
        "ancestors",
        lambda content, ids, **kwargs: {child.id: [child, root]},
    )
    assert tick._rescued_ids(env.store, [child.id]) == {child.id}


def test_unported_late_read_refuses_before_old_access(tick_core: Any) -> None:
    with pytest.raises(RuntimeError, match="not on core"):
        tick._mint_linked(tick_core.store, 1)


@pytest.mark.parametrize("held", [False, True])
def test_rescue_reads_and_writes_core_without_old_access(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    env = tick_core
    row = env.core.put("todo", tags=["rescue:builder"] if held else [])
    env.store.fetch_refs_by_ids.side_effect = AssertionError("old refs read")
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    monkeypatch.setattr(tick, "read_only_reason", lambda store: None)
    evidence = factory_rescue.RescueEvidence(step="retry cap")
    if held:
        result = factory_rescue.enter_rescue(env.store, row.id, "builder", evidence)
        assert result.skipped == "already in rescue (rescue:builder)"
    else:
        result = factory_rescue.enter_rescue(env.store, row.id, "builder", evidence)
        assert result.tagged and result.gripe_created and result.gripe_id is not None
        assert row.tags == ["rescue:builder"]


def test_core_source_hold_prevents_dispatch_without_old_access(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    root = env.core.put("todo", tags=["plan-root"])
    source = env.core.put("todo")
    root.data[tick.SOURCE_TODO_KEY] = str(source.id)
    env.core.links.side_effect = lambda ids, *, types, **kwargs: (
        [SimpleNamespace(id=1, src=root.id, dst=source.id)]
        if types == "related-to"
        else []
    )
    node = _node(root.id)
    monkeypatch.setattr(tick, "_resolve_op", lambda n: (tick.DEFAULT_OP, {}))
    monkeypatch.setattr(tick, "_dispatchable", lambda plan, n: True)
    monkeypatch.setattr(tick, "_excluded", lambda plan, n: False)
    monkeypatch.setattr(tick, "_claims", lambda n: [])
    monkeypatch.setattr(tick, "_started_slices", lambda *a, **kwargs: {})
    monkeypatch.setattr(tick._lanes, "deny_paths_for", lambda store: ())
    monkeypatch.setattr(tick._governs, "governed_skill_paths", lambda: ())
    monkeypatch.setattr(tick, "_awaits_brief", lambda *args: None)
    monkeypatch.setattr(tick, "_reland_params", lambda *args: None)
    mint = Mock(side_effect=AssertionError("held build must not mint"))
    monkeypatch.setattr(tick, "_mint_job", mint)
    result = tick.PassResult(dry_run=False)
    tick._step_dispatch(
        tick._Plan([node.id], {node.id: node}, {}),
        tick._Writer(env.store, False),
        result,
        (),
        now=env.now,
    )
    assert result.dispatch_holds == {
        node.id: f"source todo td{source.id} no longer carries factory:build"
    }
    mint.assert_not_called()


@pytest.mark.parametrize("stale", [False, True])
def test_pin_alert_read_and_write_refuse_at_old_access(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    env = tick_core
    node, release = _node(1), _node(2)
    release.meta["repo_release"] = {"tag": "sample"}
    monkeypatch.setattr(tick, "_is_pin_bump", lambda n: stale)
    monkeypatch.setattr(tick, "_pin_releases", lambda plan, n: [release])
    monkeypatch.setattr(
        tick, "_tagged_age", lambda record, now: tick.PIN_STALE_AFTER + timedelta(1)
    )
    old_alert = Mock(side_effect=AssertionError("old alert tables"))
    old_resolve = Mock(side_effect=AssertionError("old alert scan"))
    monkeypatch.setattr(tick, "raise_alert", old_alert)
    monkeypatch.setattr(tick, "resolve_stale_alerts", old_resolve)
    plan = tick._Plan([node.id], {node.id: node}, {})
    result = tick.PassResult(False)
    if stale:
        with pytest.raises(RuntimeError, match="alert writes"):
            tick._step_pin_stale(plan, tick._Writer(env.store, False), result, env.now)
    else:
        # Nothing to raise: the resolution scan is skipped, not refused.
        tick._step_pin_stale(plan, tick._Writer(env.store, False), result, env.now)
        assert result.notes[-1].startswith("pin-stale alerts: not on core yet")
    old_alert.assert_not_called()
    old_resolve.assert_not_called()
    tick._step_pin_stale(
        plan, tick._Writer(env.store, True), tick.PassResult(True), env.now
    )


def test_lane_counts_and_backoffs_read_jobs_through_jobapi(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    future = env.now + timedelta(hours=2)
    runs = [
        _run(
            10,
            1,
            "run_slice",
            "failed",
            env,
            lane="small",
            host_refusal={"until": future.isoformat()},
        ),
        _run(11, 1, "run_slice", "queued", env, lane="small"),
        _run(12, 1, "run_slice", "running", env, lane="small"),
        _run(13, 1, "run_slice", "queued", env),
        _run(
            20,
            1,
            "run_slice",
            "failed",
            env,
            lane="large",
            host_refusal={"until": future.isoformat()},
        ),
    ]
    lookup = Mock(side_effect=lambda connection, where: [] if where.data else runs)
    monkeypatch.setattr(jobapi, "runs", lookup)
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    assert lanes.live_lane_counts(env.store) == {"small": 2}
    assert lanes.lane_backoffs(env.store, env.now) == {"large": future}
    assert lookup.call_count == 3
    counted = lookup.call_args_list[0].args[1]
    assert counted.job_type == lanes.RUN_SLICE
    # The old count's states: everything but succeeded, failed, cancelled.
    assert "timed-out" in counted.states and "failed" not in counted.states
    assert lookup.call_args_list[1].args == (
        env.connection,
        jobapi.Where(job_type=lanes.RUN_SLICE),
    )
    assert lookup.call_args_list[-1].args == (
        env.connection,
        jobapi.Where(job_type=lanes.RUN_SLICE, data={"lane": None}),
    )


def test_legacy_explicit_null_lane_backoff_is_not_an_absent_lane(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    future = env.now + timedelta(hours=2)
    explicit_null = _run(
        10, 1, "run_slice", "failed", env, host_refusal={"until": future.isoformat()}
    )
    absent = _run(11, 1, "run_slice", "failed", env)
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    monkeypatch.setattr(
        jobapi,
        "runs",
        lambda connection, where: (
            [explicit_null] if where.data else [explicit_null, absent]
        ),
    )
    assert lanes.lane_backoffs(env.store, env.now) == {"None": future}


def test_native_lane_reads_execution_data_instead_of_fair_share_class(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    future = env.now + timedelta(hours=2)
    selected = _run(
        10,
        1,
        "run_slice",
        "running",
        env,
        lane="code",
        host_refusal={"until": future.isoformat()},
    )
    selected.data["lane"] = "lane-a"
    unselected = _run(11, 1, "run_slice", "queued", env, lane="code")
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    monkeypatch.setattr(
        jobapi, "runs", lambda connection, where: [selected, unselected]
    )
    assert lanes.execution_lane(selected) == "lane-a"
    assert lanes.execution_lane(unselected) is None
    assert lanes.live_lane_counts(env.store) == {"lane-a": 1}
    assert lanes.lane_backoffs(env.store, env.now) == {"lane-a": future}


def test_native_explicit_null_lane_retains_its_own_backoff_group(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    future = env.now + timedelta(hours=2)
    selected = _run(
        10,
        1,
        "run_slice",
        "failed",
        env,
        lane="code",
        host_refusal={"until": future.isoformat()},
    )
    selected.data["lane"] = None
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    monkeypatch.setattr(jobapi, "runs", lambda connection, where: [selected])
    assert lanes.lane_backoffs(env.store, env.now) == {"None": future}


def test_open_breaker_asks_read_core_and_exclude_closed_and_retired(
    tick_core: Any,
) -> None:
    env = tick_core
    env.core.find.side_effect = lambda **kwargs: _find(env, **kwargs)
    live = env.core.put("todo", data={"breaker": {"lanes": ["small"]}})
    env.core.put("todo", data={"breaker": {"lanes": ["large"]}}, tags=["STATUS:done"])
    retired = env.core.put("todo", data={"breaker": {"lanes": ["other"]}})
    retired.retired_at = env.now
    env.core.put("todo", data={"breaker": []})
    assert lane_breaker._open_breaker_asks(env.store) == [
        (live.id, {"lanes": ["small"]})
    ]
    assert lane_breaker.tripped_lanes(env.store) == {"small"}
