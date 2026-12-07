"""Exploration history probes runs and refuses its unmapped content-id floor."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from precis import jobapi
from precis.todocore import read
from precis.utils.llm import suitability


@pytest.fixture
def explore(monkeypatch: pytest.MonkeyPatch) -> Any:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    queries: list[str] = []

    def execute(query: str) -> Any:
        queries.append(query)
        assert query == "SELECT now()"
        return SimpleNamespace(fetchone=lambda: (now,))

    connection = SimpleNamespace(execute=execute)
    store = Mock(pool=SimpleNamespace(connection=lambda: nullcontext(connection)))
    store.get_ref.side_effect = AssertionError("old todo read")
    old = Mock(side_effect=AssertionError("old build history"))
    monkeypatch.setattr(suitability.job_history_outside, "build_runs", old)
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "todo")
    reader = Mock(side_effect=AssertionError("todo read"))
    monkeypatch.setattr(read, "reader", reader)
    runs = Mock(return_value=[])
    monkeypatch.setattr(jobapi, "runs", runs)
    return SimpleNamespace(
        store=store,
        connection=connection,
        runs=runs,
        old=old,
        now=now,
        queries=queries,
        reader=reader,
    )


def _run(env: Any, **data: Any) -> Any:
    return SimpleNamespace(
        id=1,
        job_type="run_slice",
        executor="worker",
        params={"todo_id": 10},
        idem_key=None,
        origin="factory",
        requires=[],
        data=data,
        created_at=env.now,
        finished_at=None,
    )


def test_empty_exploration_window_uses_only_jobapi(explore: Any) -> None:
    assert suitability.build_runs(explore.store, window_days=4) == []
    explore.runs.assert_called_once_with(
        explore.connection,
        jobapi.Where(job_type="run_slice", since=explore.now - timedelta(days=4)),
    )
    assert explore.queries == ["SELECT now()"]
    explore.old.assert_not_called()
    explore.reader.assert_not_called()


def test_eligible_exploration_evidence_refuses_before_old_or_todo_reads(
    explore: Any,
) -> None:
    explore.runs.return_value = [
        _run(explore, lane="small", adapter="local", model="tiny", task_kind="build")
    ]
    with pytest.raises(RuntimeError, match="scan floor has no core contract"):
        suitability.build_runs(
            explore.store, model="tiny", adapter="local", task_kind="build"
        )
    explore.old.assert_not_called()
    explore.reader.assert_not_called()
    explore.store.get_ref.assert_not_called()


def test_ineligible_probe_rows_keep_the_noop(explore: Any) -> None:
    boundary = _run(explore, lane="small", adapter="local")
    boundary.created_at = explore.now - timedelta(days=30)
    explore.runs.return_value = [
        boundary,
        _run(explore, adapter="local"),
        _run(explore, lane="small", adapter=None),
        _run(explore, lane="small", adapter="other", model="tiny", task_kind="build"),
        _run(explore, lane="small", adapter="local", model="other", task_kind="build"),
        _run(explore, lane="small", adapter="local", model="tiny", task_kind="other"),
    ]
    assert (
        suitability.build_runs(
            explore.store, model="tiny", adapter="local", task_kind="build"
        )
        == []
    )
    explore.old.assert_not_called()


def test_present_null_lane_and_unnamed_model_are_eligible(explore: Any) -> None:
    explore.runs.return_value = [_run(explore, lane=None, adapter="local", model="")]
    with pytest.raises(RuntimeError, match="scan floor"):
        suitability.build_runs(explore.store, model=suitability.UNNAMED_MODEL)


def test_core_todo_without_job_run_refuses_before_old_join(
    explore: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    assert suitability.build_runs(explore.store) == []
    explore.runs.return_value = [_run(explore, lane="small", adapter="local")]
    with pytest.raises(RuntimeError, match="requires job.run"):
        suitability.build_runs(explore.store)
    explore.old.assert_not_called()
    assert explore.runs.call_count == 2


def test_legacy_build_history_keeps_its_sql_filter_arguments(
    explore: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    monkeypatch.setattr(read, "on_core", lambda kind: False)
    explore.old.side_effect = None
    explore.old.return_value = [
        (
            "small",
            "tiny",
            "local",
            "build",
            "code",
            explore.now.date(),
            True,
            {},
            False,
            None,
        )
    ]
    result = suitability.build_runs(
        explore.store, model="tiny", adapter="local", task_kind="build", window_days=4
    )
    assert result == [
        suitability.BuildRun(
            "small", "tiny", "local", "build", "code", explore.now.date(), True, False
        )
    ]
    explore.old.assert_called_once_with(
        explore.connection,
        filters=" AND COALESCE(NULLIF(j.meta->>'model', ''), %s) = %s AND j.meta->>'adapter' = %s AND j.meta->>'task_kind' = %s",
        params=[
            suitability.UNNAMED_MODEL,
            "build_signal",
            4,
            4,
            suitability.UNNAMED_MODEL,
            "tiny",
            "local",
            "build",
        ],
        floor_slack=suitability._BUILD_RUNS_FLOOR_SLACK,
    )
