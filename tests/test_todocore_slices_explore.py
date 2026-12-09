"""Exploration history and the suitability rollup read build runs from job.run."""

from __future__ import annotations

import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from precis import content, jobapi, llm_catalog
from precis.todocore import read
from precis.utils.llm import recipes, suitability

LANDED = {"land": {"result": "landed", "at": "2026-11-30T10:00:00Z"}}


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
    bound = object()
    reader = Mock(return_value=bound)
    monkeypatch.setattr(read, "reader", reader)
    todos: dict[int, Any] = {}

    def records(found: Any, ids: Any) -> dict[int, Any]:
        assert found is bound
        return {id: todos[id] for id in ids if id in todos}

    records_mock = Mock(side_effect=records)
    monkeypatch.setattr(read, "records", records_mock)
    runs = Mock(return_value=[])
    monkeypatch.setattr(jobapi, "runs", runs)
    monkeypatch.setattr(recipes, "lookup", lambda source: None)
    # The copy ledger: an uncopied database unless a test says otherwise.
    copied = Mock(return_value=False)
    monkeypatch.setattr(content, "is_copied", copied)
    return SimpleNamespace(
        store=store,
        connection=connection,
        runs=runs,
        old=old,
        now=now,
        queries=queries,
        reader=reader,
        records=records_mock,
        todos=todos,
        copied=copied,
    )


def _run(env: Any, *, todo: Any = 10, **data: Any) -> Any:
    return SimpleNamespace(
        id=1,
        job_type="run_slice",
        executor="worker",
        params={"todo_id": todo},
        idem_key=None,
        origin="factory",
        requires=[],
        data=data,
        created_at=env.now,
        finished_at=None,
    )


def _todo(id: int, type: str = "todo", **data: Any) -> Any:
    return SimpleNamespace(id=id, type=type, data=data, state={})


def _row(env: Any, **fields: Any) -> suitability.BuildRun:
    base: dict[str, Any] = {
        "lane": "small",
        "model": "tiny",
        "adapter": "local",
        "task_kind": "build",
        "source": "code",
        "day": env.now.date(),
        "explored": False,
        "outcome": None,
    }
    base.update(fields)
    return suitability.BuildRun(**base)


def test_empty_exploration_window_uses_only_jobapi(explore: Any) -> None:
    assert suitability.build_runs(explore.store, window_days=4) == []
    explore.runs.assert_called_once_with(
        explore.connection,
        jobapi.Where(job_type="run_slice", since=explore.now - timedelta(days=4)),
    )
    assert explore.queries == ["SELECT now()"]
    explore.old.assert_not_called()
    explore.reader.assert_not_called()
    explore.copied.assert_not_called()


def test_eligible_exploration_evidence_builds_rows_from_runs(explore: Any) -> None:
    explore.todos[10] = _todo(10, task_class="code")
    explore.runs.return_value = [
        _run(
            explore,
            lane="small",
            adapter="local",
            model="tiny",
            task_kind="build",
            explore=True,
            build_signal=LANDED,
        )
    ]
    assert suitability.build_runs(
        explore.store, model="tiny", adapter="local", task_kind="build"
    ) == [_row(explore, explored=True, outcome=True)]
    explore.old.assert_not_called()
    explore.store.get_ref.assert_not_called()
    explore.reader.assert_called_once_with(explore.connection)
    assert explore.queries == ["SELECT now()"]
    # Served wholly by job.run and core: no old access, so no ledger read.
    explore.copied.assert_not_called()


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
    # The old projection read str() of a NULL lane; the row keeps that spelling.
    assert suitability.build_runs(explore.store, model=suitability.UNNAMED_MODEL) == [
        _row(explore, lane="None", model=suitability.UNNAMED_MODEL, task_kind="unknown")
    ]


def test_absent_or_empty_model_reads_as_unnamed(explore: Any) -> None:
    explore.runs.return_value = [
        _run(explore, lane="small", adapter="local", task_kind="build"),
        _run(explore, lane="small", adapter="local", model="", task_kind="build"),
        _run(explore, lane="small", adapter="local", model="tiny", task_kind="build"),
    ]
    rows = suitability.build_runs(explore.store)
    assert [r.model for r in rows] == [
        suitability.UNNAMED_MODEL,
        suitability.UNNAMED_MODEL,
        "tiny",
    ]


def test_only_code_todos_count_and_todos_are_read_in_one_batch(explore: Any) -> None:
    explore.todos.update(
        {
            10: _todo(10, task_class="code"),
            11: _todo(11, task_class="validate"),
            12: _todo(12),
            13: _todo(13, type="gripe", task_class="validate"),
        }
    )
    explore.runs.return_value = [
        _run(explore, todo=todo, lane=f"l{n}", adapter="local", task_kind="build")
        for n, todo in enumerate([10, 11, 12, 13, 99, "x1", None, 10])
    ]
    rows = suitability.build_runs(explore.store)
    # 11 is a validate todo; every other run is a code build: an absent
    # class, a missing or non-todo record and an unparseable id all read
    # as code, as the old LEFT JOIN's default did.
    assert [r.lane for r in rows] == ["l0", "l2", "l3", "l4", "l5", "l6", "l7"]
    assert {r.source for r in rows} == {"code"}
    explore.records.assert_called_once()
    assert sorted(explore.records.call_args.args[1]) == [10, 11, 12, 13, 99]


def test_attempt_free_gate_failure_is_no_outcome(explore: Any) -> None:
    gate_fail = {"outcome": {"gate_pass": False}}
    explore.runs.return_value = [
        _run(explore, lane="a", adapter="local", **gate_fail),
        _run(explore, lane="b", adapter="local", attempt_free="true", **gate_fail),
        _run(explore, lane="c", adapter="local", outcome={"gate_pass": True}),
        _run(
            explore,
            lane="d",
            adapter="local",
            attempt_free="true",
            build_signal={"review": {"verdict": "FIX", "at": "2026-11-30T09:00Z"}},
            **gate_fail,
        ),
    ]
    rows = suitability.build_runs(explore.store)
    assert [(r.lane, r.outcome) for r in rows] == [
        ("a", False),
        ("b", None),
        ("c", None),
        ("d", False),
    ]


def test_days_are_utc_and_explore_reads_the_stamp(explore: Any) -> None:
    late = _run(explore, lane="a", adapter="local", explore="true")
    # 01:30 on 1 December at +02:00 is 23:30 UTC on 30 November: the local
    # date and the UTC date differ whatever the runner's own zone is.
    late.created_at = datetime(2026, 12, 1, 1, 30, tzinfo=timezone(timedelta(hours=2)))
    explore.runs.return_value = [
        late,
        _run(explore, lane="b", adapter="local", explore=False),
        _run(explore, lane="c", adapter="local", explore=None),
    ]
    rows = suitability.build_runs(explore.store)
    assert [(r.lane, r.day, r.explored) for r in rows] == [
        ("a", datetime(2026, 11, 30).date(), True),
        ("b", explore.now.date(), False),
        ("c", explore.now.date(), False),
    ]


def test_build_explore_counts_count_tries_from_runs(explore: Any) -> None:
    def build(model: str, **data: Any) -> Any:
        return _run(
            explore,
            lane="small",
            adapter="local",
            task_kind="build",
            model=model,
            **data,
        )

    explore.runs.return_value = [
        build("tiny", explore=True),
        build("tiny", explore=True, build_signal=LANDED),
        build("tiny", build_signal=LANDED),
        build("big", explore=True),
        build("big", outcome={"gate_pass": False}),
    ]
    outcomes, tried = suitability.build_explore_counts(
        explore.store, adapter="local", task_kind="build", source="code"
    )
    assert outcomes == {"tiny": 2, "big": 1}
    assert tried == {"tiny": 2, "big": 1}
    explore.old.assert_not_called()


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


@pytest.mark.parametrize("core_todos", [True, False])
def test_no_job_run_on_a_copied_database_refuses_before_any_job_read(
    explore: Any, monkeypatch: pytest.MonkeyPatch, core_todos: bool
) -> None:
    # The old job refs froze at the copy; job.run holds every build since.
    # Both job readers (jobapi.runs off job.run, and the SQL join) read them,
    # and an empty frozen window would read as "no builds", whatever the
    # todo switch says.
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    monkeypatch.setattr(read, "on_core", lambda kind: core_todos and kind == "todo")
    explore.copied.return_value = True
    explore.runs.side_effect = AssertionError("frozen job read (jobapi)")
    with pytest.raises(RuntimeError, match=r"PRECIS_JOB_RUN=1"):
        suitability.build_runs(explore.store)
    explore.runs.assert_not_called()
    explore.old.assert_not_called()
    explore.copied.assert_called_once_with(explore.store)


def test_job_run_on_a_copied_database_without_core_todos_refuses(
    explore: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: False)
    monkeypatch.setattr(content, "is_copied", lambda store: True)
    explore.store.fetch_refs_by_ids.side_effect = AssertionError("frozen todo read")
    # An empty window needs no todo class and stays empty.
    assert suitability.build_runs(explore.store) == []
    # A post-copy validate todo is absent from the frozen refs: reading them
    # would count its run as a code build.
    explore.runs.return_value = [_run(explore, lane="small", adapter="local")]
    with pytest.raises(RuntimeError, match="PRECIS_CORE_KINDS=todo"):
        suitability.build_runs(explore.store)
    explore.store.fetch_refs_by_ids.assert_not_called()
    explore.store.get_ref.assert_not_called()
    explore.records.assert_not_called()


def test_job_run_beside_uncopied_old_todos_reads_them_in_one_batch(
    explore: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "on_core", lambda kind: False)
    monkeypatch.setattr(content, "is_copied", lambda store: False)
    explore.store.fetch_refs_by_ids.return_value = {
        10: SimpleNamespace(kind="todo", meta={"task_class": "validate"}),
        11: SimpleNamespace(kind="gripe", meta={"task_class": "validate"}),
        12: SimpleNamespace(kind="todo", meta={"task_class": "code"}),
    }
    explore.runs.return_value = [
        _run(explore, todo=todo, lane=f"l{todo}", adapter="local")
        for todo in (10, 11, 12, 13, 10)
    ]
    rows = suitability.build_runs(explore.store)
    assert [r.lane for r in rows] == ["l11", "l12", "l13"]
    explore.store.fetch_refs_by_ids.assert_called_once_with(
        [10, 11, 12, 13], include_deleted=True
    )
    explore.store.get_ref.assert_not_called()
    explore.records.assert_not_called()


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


@pytest.fixture
def rollup_env(explore: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The rollup over the explore fixture: an empty call log, one card."""

    def execute(query: str, params: Any = None) -> Any:
        explore.queries.append(query)
        if query == "SELECT now()":
            return SimpleNamespace(fetchone=lambda: (explore.now,))
        assert "FROM llm_call_log" in query
        return SimpleNamespace(fetchall=lambda: [])

    explore.connection.execute = execute
    card = SimpleNamespace(id=5, meta={})
    explore.store.find_ref_by_meta.return_value = card
    explore.store.update_ref.side_effect = AssertionError("frozen card write")
    monkeypatch.setattr(
        llm_catalog, "list_reviews", Mock(side_effect=AssertionError("review read"))
    )
    monkeypatch.setattr(
        llm_catalog, "append_review", Mock(side_effect=AssertionError("review write"))
    )
    explore.runs.return_value = [
        _run(
            explore,
            lane="small",
            adapter="local",
            model="tiny",
            task_kind="build",
            build_signal=LANDED,
        )
    ]
    return explore


def test_rollup_reads_the_copy_ledger_once(
    rollup_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Old job rows and old cards: two old accesses, one gate, one ledger read.
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    monkeypatch.setattr(read, "on_core", lambda kind: False)
    rollup_env.old.side_effect = None
    rollup_env.old.return_value = [
        ("small", "tiny", "local", "build", "code", rollup_env.now.date())
        + (False, {}, False, None)
    ]
    rows = suitability.rollup(rollup_env.store, write=False)
    assert [(r.model, r.n, r.carded) for r in rows] == [("tiny", 1, True)]
    rollup_env.copied.assert_called_once_with(rollup_env.store)


def test_rollup_folds_job_run_builds_into_buckets(rollup_env: Any) -> None:
    rows = suitability.rollup(rollup_env.store, write=False)
    assert [(r.model, r.adapter, r.task_kind, r.n, r.carded) for r in rows] == [
        ("tiny", "local", "build", 1, True)
    ]
    rollup_env.old.assert_not_called()


@pytest.mark.parametrize("write", [True, False])
def test_rollup_reads_and_writes_no_card_on_a_copied_database(
    rollup_env: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    write: bool,
) -> None:
    monkeypatch.setattr(content, "is_copied", lambda store: True)
    rollup_env.store.find_ref_by_meta.side_effect = AssertionError("frozen card read")
    with caplog.at_level(logging.INFO, logger=suitability.__name__):
        rows = suitability.rollup(rollup_env.store, write=write)
    # No card: the no-card (uniform) prior plus the one landed build.
    assert [(r.model, r.carded, r.written, r.alpha, r.beta) for r in rows] == [
        ("tiny", False, False, 2.0, 1.0)
    ]
    rollup_env.store.find_ref_by_meta.assert_not_called()
    rollup_env.store.update_ref.assert_not_called()
    stood = [r for r in caplog.records if "stood down" in r.getMessage()]
    assert [r.levelno for r in stood] == ([logging.INFO] if write else [])


def test_rollup_writes_cards_when_not_copied(
    rollup_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollup_env.store.update_ref.side_effect = None
    monkeypatch.setattr(llm_catalog, "list_reviews", Mock(return_value=[]))
    append = Mock()
    monkeypatch.setattr(llm_catalog, "append_review", append)
    rows = suitability.rollup(rollup_env.store, write=True)
    assert [(r.model, r.written) for r in rows] == [("tiny", True)]
    rollup_env.store.update_ref.assert_called_once()
    append.assert_called_once()
