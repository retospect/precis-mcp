"""Slice helper reads and writes with old content and SQL doors poisoned."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from precis import jobapi, jobrun
from precis.errors import BadInput
from precis.plans import logbook, outcome
from precis.todocore import read
from precis.workers import gripe_dispatch, release_fix_handoff, repo_land, run_state
from precis.workers.executors import _common as common
from precis.workers.executors import claude_inproc
from tests.test_claim_order import _run
from tests.test_todocore_claim_path import Core
from tests.test_todocore_load import AT, _record


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> Core:
    env = Core(monkeypatch)
    env.store.recent_refs = Mock(side_effect=AssertionError("old recent refs"))
    return env


def test_prior_picks_reads_core_siblings_and_run_history(core: Core) -> None:
    core.rows.update(
        {
            1: _record(1, tags=["plan-root"]),
            2: _record(2, 1, data={"task_class": "code"}),
            3: _record(3, 1, data={"task_class": "validate"}),
        }
    )
    core.jobs = [
        _run(
            id=100,
            parent=2,
            job_type="run_slice",
            data={"model": "model", "lane": "lane", "outcome": {"gate_pass": True}},
        ),
        _run(id=101, parent=2, job_type="other"),
    ]
    picks = outcome.prior_picks(core.store, 3, strict=True)
    assert len(picks) == 1
    assert (picks[0].todo_id, picks[0].job_id, picks[0].model) == (2, 100, "model")
    assert picks[0].gate_pass is True
    assert outcome.prior_picks(core.store, 1, strict=True) == []
    core.conn.execute.assert_not_called()


def test_execution_lane_is_run_scratch_not_the_queue_share_key(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = Mock()
    monkeypatch.setattr(jobrun, "data_put", saved)
    common.set_meta(core.conn, 100, lane="builder", adapter="adapter")
    saved.assert_called_once_with(
        core.conn, 100, {"lane": "builder", "adapter": "adapter"}
    )
    core.conn.execute.assert_not_called()


def test_detached_handle_and_deadline_updates_use_the_run_holder(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder = jobrun.Holder("host", "process", "boot")
    monkeypatch.setattr(run_state, "_holder", lambda: holder)
    handle_set, deadline, close, saved = (Mock(return_value=True) for _ in range(4))
    monkeypatch.setattr(jobrun, "handle_set", handle_set)
    monkeypatch.setattr(jobrun, "deadline", deadline)
    monkeypatch.setattr(jobrun, "handle_close", close)
    monkeypatch.setattr(jobrun, "data_put", saved)
    ctx = claude_inproc._build_dispatch_context(core.store, 100, "land", {})
    handle = {"pid": 42}
    ctx.set_meta(
        compute_handle=handle,
        compute_handle_released=False,
        deadline=AT.timestamp(),
        marker="kept",
    )
    handle_set.assert_called_once_with(core.conn, 100, holder, handle)
    deadline.assert_called_once_with(core.conn, 100, AT, holder)
    close.assert_not_called()
    saved.assert_called_once_with(core.conn, 100, {"marker": "kept"})
    ctx.set_meta(compute_handle_released=True)
    close.assert_called_once_with(core.conn, 100)
    core.conn.execute.assert_not_called()


@pytest.mark.parametrize("field", ["compute_handle", "deadline"])
def test_detached_updates_refuse_a_lost_holder_before_scratch_writes(
    core: Core, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setattr(run_state, "_holder", lambda: jobrun.Holder("h", "p", "b"))
    monkeypatch.setattr(jobrun, "handle_set", Mock(return_value=False))
    monkeypatch.setattr(jobrun, "deadline", Mock(return_value=False))
    saved = Mock()
    monkeypatch.setattr(jobrun, "data_put", saved)
    ctx = claude_inproc._build_dispatch_context(core.store, 100, "land", {})
    with pytest.raises(RuntimeError, match="lost the run holder"):
        ctx.set_meta(
            **{field: AT.timestamp() if field == "deadline" else {}}, marker="x"
        )
    saved.assert_not_called()


def test_prior_picks_caps_siblings_by_metadata_edit_clock(core: Core) -> None:
    core.rows.update(
        {
            1: _record(1, tags=["plan-root"]),
            2: _record(2, 1, edited_at=AT + timedelta(days=1)),
            3: _record(3, 1, edited_at=AT + timedelta(days=2)),
            4: _record(4, 1, created_at=AT + timedelta(hours=1)),
        }
    )
    core.jobs = [
        _run(id=100, parent=2, job_type="run_slice"),
        _run(id=101, parent=4, job_type="run_slice"),
    ]
    picks = outcome.prior_picks(core.store, 3, limit=1, strict=True)
    assert [(pick.todo_id, pick.job_id) for pick in picks] == [(4, 101)]
    core.conn.execute.assert_not_called()


def test_prior_picks_refuses_truncated_run_history_without_an_edit_clock(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    core.rows.update({1: _record(1), 2: _record(2, 1), 3: _record(3, 1)})
    core.jobs = [
        _run(id=100 + index, parent=2, job_type="run_slice") for index in range(26)
    ]
    runs = Mock(side_effect=core.runs)
    monkeypatch.setattr(jobapi, "runs", runs)
    with pytest.raises(RuntimeError, match="run history over 25 needs metadata-edit"):
        outcome.prior_picks(core.store, 3, strict=True)
    assert runs.call_args.kwargs["limit"] == 26
    assert outcome.prior_picks(core.store, 3) == []
    core.jobs.pop()
    assert len(outcome.prior_picks(core.store, 3, strict=True)) == 25
    core.conn.execute.assert_not_called()


def test_category_stats_reads_run_scratch_and_interpolates_positive_deciles(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = [
        _run(id=100, data={"outcome": {"cost_usd": 0, "wall_s": 0}}),
        _run(id=101, data={"outcome": {"cost_usd": 1, "wall_s": 10}}),
        _run(id=102, data={"outcome": {"cost_usd": 11, "wall_s": 110}}),
        _run(id=103, data={"outcome": {"cost_usd": 999, "wall_s": 999}}),
        _run(id=104),
    ]
    get = Mock(return_value=runs)
    monkeypatch.setattr(jobapi, "runs", get)
    assert outcome.category_stats(core.conn, "repair", exclude_job_id=103) == {
        "n": 3,
        "cost_p10": 2.0,
        "wall_p10": 20.0,
    }
    assert get.call_args.args[1] == jobapi.Where(
        job_type="run_slice", data={"task_kind": "repair"}
    )
    core.conn.execute.assert_not_called()


def test_build_outcome_reads_core_task_class(core: Core) -> None:
    core.rows[2] = _record(2, data={"task_class": "document"})
    record = outcome.build_outcome(
        core.store,
        job_id=100,
        job_meta={},
        todo_id=2,
        handle={},
        exit_code=0,
        is_error=False,
        denied=None,
        vanished=False,
        budget_note=None,
        test_failure=None,
        tests_observed=False,
        nothing=None,
        clean=True,
        max_turns=None,
        cost_usd=None,
    )
    assert record["tests_expected"] is False
    core.conn.execute.assert_not_called()


def test_run_signal_merge_locks_and_preserves_other_signals(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run(id=100, data={outcome.BUILD_SIGNAL_KEY: {"review": {"verdict": "LAND"}}})
    held = Mock(return_value=run)
    saved = Mock()
    monkeypatch.setattr(jobapi, "hold", held)
    monkeypatch.setattr(jobrun, "data_put", saved)
    outcome.record_build_signal(core.store, 100, "land", "landed", by_job=101)
    held.assert_called_once_with(core.conn, 100)
    signal = saved.call_args.args[2][outcome.BUILD_SIGNAL_KEY]
    assert signal["review"] == {"verdict": "LAND"}
    assert signal["land"]["result"] == "landed"
    assert signal["land"]["job"] == 101
    outcome.record_verdict(core.store, 100, "fail", by="review", note="reason")
    assert saved.call_args.args[2]["verdict"]["note"] == "reason"
    core.conn.execute.assert_not_called()


def test_open_build_roots_reads_core_chain_and_undirected_gripe_link(
    core: Core,
) -> None:
    core.rows.update(
        {
            1: _record(1, tags=["plan-root"]),
            2: _record(2, 1, data={"op": "run_slice"}),
            3: _record(3, type="gripe"),
        }
    )
    core.edges = [(3, "related-to", 1)]
    assert gripe_dispatch.open_build_roots(core.store, [3]) == {3: [1]}
    assert gripe_dispatch.open_build_roots(core.store, []) == {}
    core.conn.execute.assert_not_called()


def test_core_logbook_has_standalone_noop_and_quest_refusal(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    core.rows.update({1: _record(1), 2: _record(2, type="quest")})
    core.content.links.side_effect = None
    core.content.links.return_value = []
    old_append = Mock(side_effect=AssertionError("old quest append"))
    monkeypatch.setattr(logbook, "append_entry", old_append)
    assert logbook.log_plan_event(core.store, 1, "landed", root=1) is None
    core.content.links.return_value = [SimpleNamespace(type="serves", dst=2)]
    with pytest.raises(BadInput, match="quest logbook"):
        logbook.log_plan_event(core.store, 1, "landed", root=1)
    old_append.assert_not_called()


def test_release_handoff_mints_core_gripe_link_and_root_receipt(core: Core) -> None:
    gripe = _record(4, type="gripe")
    core.content.put.return_value = gripe
    state: dict[str, Any] = {"gripes": {}, "jobs": []}
    assert (
        release_fix_handoff._mint_gripe(
            core.store,
            text="repair detail",
            digest="digest",
            todo_id=2,
            root=1,
            job_id=100,
            rn="",
            state=state,
        )
        == 4
    )
    assert core.content.put.call_args.kwargs["tags"] == [
        "STATUS:open",
        release_fix_handoff.ORIGIN_TAG,
        release_fix_handoff.CLUSTER_TAG,
    ]
    core.content.link.assert_called_once_with(2, "related-to", 4)
    assert state["gripes"] == {"digest": "gr4"}
    core.content.edit.assert_called_once_with(
        1,
        data={release_fix_handoff.STATE_KEY: {"gripes": {"digest": "gr4"}, "jobs": []}},
    )


def test_marker_noop_and_scoped_unfixed_comments_read_core_todos(core: Core) -> None:
    append = Mock()
    assert (
        release_fix_handoff.file_markers(
            core.store, todo_id=2, job_id=100, handoff="nothing", append_comment=append
        )
        == []
    )
    core.rows.update({1: _record(1, tags=["plan-root"]), 2: _record(2, 1)})
    assert (
        release_fix_handoff.file_markers(
            core.store,
            todo_id=2,
            job_id=100,
            handoff="unfixed: residual failure",
            append_comment=append,
        )
        == []
    )
    append.assert_not_called()
    core.rows[2] = _record(2, 1, data={"land_target": "release/r3"})
    assert (
        release_fix_handoff.file_markers(
            core.store,
            todo_id=2,
            job_id=100,
            handoff="unfixed: residual failure",
            append_comment=append,
        )
        == []
    )
    assert append.call_args.args[1] == 1
    assert "residual failure" in append.call_args.args[2]
    assert core.content.edit.call_args.args == (1,)
    assert core.content.edit.call_args.kwargs["data"] == {
        release_fix_handoff.STATE_KEY: {"gripes": {}, "jobs": [100]}
    }


def test_mixed_core_release_gripe_mint_refuses_before_write(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "todo")
    with pytest.raises(RuntimeError, match="todo and gripe on core together"):
        release_fix_handoff._mint_gripe(
            core.store,
            text="detail",
            digest="digest",
            todo_id=2,
            root=1,
            job_id=100,
            rn="",
            state={"gripes": {}, "jobs": []},
        )
    core.content.put.assert_not_called()


def test_repo_land_floor_uses_core_stamp(core: Core) -> None:
    ctx = SimpleNamespace(store=core.store)
    assert not repo_land._stamp_floor(ctx, 2, 0)
    assert repo_land._stamp_floor(ctx, 2, 100)
    core.content.edit.assert_called_once_with(2, data={repo_land.BUILD_FLOOR_KEY: 100})
