"""Bounded sweeps select runs, validate documents and retain transaction locks."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers import state_runs, sweep_runs

job_database = fixtures.job_database
job_connection = fixtures.job_connection
HOLDER = jobrun.Holder("test", "test", "test")
PAST = datetime(2000, 1, 1, tzinfo=UTC)
NOW = datetime.now(UTC)
FUTURE = NOW + timedelta(days=1)
LEASE = timedelta(hours=1)
CHILDREN = {"kind": "children_done"}


def _get(connection: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(connection, number)
    assert run is not None
    return run


def _run(
    connection: psycopg.Connection[Any],
    state: str = "waiting_children",
    *,
    wake: dict[str, Any] | None = None,
    due_at: datetime = PAST,
    data: Any = None,
) -> jobrun.Run:
    number, created = jobrun.put(
        connection, "demo", "lane", "writer", due_at=PAST, data=data
    )
    assert created
    if state != "queued":
        taken = jobrun.take(connection, number, HOLDER, LEASE)
        assert taken is not None
        if state in jobrun.TERMINAL:
            assert state_runs.finish(connection, number, taken.claim, state) is not None
        elif state != "running":
            assert state_runs.park(
                connection, number, taken.claim, state, wake=wake, due_at=due_at
            )
    return _get(connection, number)


def _assert_woken(
    connection: psycopg.Connection[Any], changed: list[jobrun.Run], ids: list[int]
) -> None:
    assert [run.id for run in changed] == ids
    assert changed == [_get(connection, number) for number in ids]
    assert all(run.state == "queued" and run.wake is None for run in changed)


def test_wake_due_filters_state_kind_and_strict_due_time(
    job_connection: psycopg.Connection[Any],
) -> None:
    connection = job_connection
    due = _run(connection, "waiting_time", wake={"kind": "at_time"})
    untouched = [
        _run(connection, "waiting_time", wake={"kind": "at_time"}, due_at=FUTURE),
        _run(connection, "waiting_time", wake=CHILDREN),
        _run(connection, wake={"kind": "at_time"}),
        _run(connection, "waiting_time"),
    ]
    # A run due exactly now wakes, as the old timed wake did.
    due_now = _run(connection, "waiting_time", wake={"kind": "at_time"}, due_at=NOW)
    changed = sweep_runs.wake_due(connection, now=NOW, limit=20)
    _assert_woken(connection, changed, [due.id, due_now.id])
    assert [_get(connection, run.id) for run in untouched] == untouched


def test_children_done_requires_every_child_to_exist_and_be_terminal(
    job_connection: psycopg.Connection[Any],
) -> None:
    connection = job_connection
    ended = [_run(connection, state) for state in jobrun.TERMINAL]
    running = _run(connection, "running")

    def parent(ids: list[int], state: str = "waiting_children") -> jobrun.Run:
        return _run(
            connection,
            state,
            wake={"kind": "children_done", "payload": {"child_job_ids": ids}},
        )

    done = parent([run.id for run in ended])
    duplicate = parent([ended[0].id, ended[0].id])
    missing = max(run.id for run in ended) + 1_000_000
    untouched = [
        parent([ended[0].id, running.id]),
        parent([ended[0].id, missing]),
        parent([missing]),
        parent([ended[0].id], "waiting_time"),
        _run(connection, wake={"kind": "at_time"}),
    ]
    changed = sweep_runs.wake_children_done(connection, now=NOW, limit=20)
    _assert_woken(connection, changed, [done.id, duplicate.id])
    assert [_get(connection, run.id) for run in untouched] == untouched


@pytest.mark.parametrize(
    "wake",
    [
        None,
        [],
        "invalid",
        {},
        {"kind": "children_done"},
        {"kind": "children_done", "payload": []},
        {"kind": "children_done", "payload": "invalid"},
        {"kind": "children_done", "payload": {}},
        {"kind": "children_done", "payload": {"child_job_ids": None}},
        {"kind": "children_done", "payload": {"child_job_ids": []}},
        {"kind": "children_done", "payload": {"child_job_ids": "1"}},
        {"kind": "children_done", "payload": {"child_job_ids": ["1"]}},
        {"kind": "children_done", "payload": {"child_job_ids": [True]}},
        {"kind": "children_done", "payload": {"child_job_ids": [1.0]}},
        {"kind": "children_done", "payload": {"child_job_ids": [{}]}},
        {"kind": "children_done", "payload": {"child_job_ids": [2**100]}},
        {"kind": "children_done", "payload": {"child_job_ids": [-(2**100)]}},
    ],
)
def test_children_done_leaves_malformed_wake_untouched(
    job_connection: psycopg.Connection[Any], wake: Any
) -> None:
    connection = job_connection
    child = _run(connection, "succeeded")
    assert child.id == 1
    run = _run(connection, wake=CHILDREN)
    fixtures.seed_run_fields(connection, run.id, wake=wake)
    before = _get(connection, run.id)
    assert sweep_runs.wake_children_done(connection, now=NOW, limit=10) == []
    assert _get(connection, run.id) == before


def test_children_overdue_filters_state_kind_and_numeric_deadline(
    job_connection: psycopg.Connection[Any],
) -> None:
    connection = job_connection
    due = [
        _run(connection, wake={**CHILDREN, "deadline": int(PAST.timestamp())}),
        _run(connection, wake={**CHILDREN, "deadline": NOW.timestamp()}),
    ]
    untouched = [
        _run(connection, wake={**CHILDREN, "deadline": FUTURE.timestamp()}),
        _run(connection, wake={"kind": "at_time", "deadline": 0}),
        _run(connection, "waiting_time", wake={**CHILDREN, "deadline": 0}),
        _run(connection, wake=CHILDREN, data={"wake_deadline": 0}),
    ]
    changed = sweep_runs.wake_children_overdue(connection, now=NOW, limit=20)
    _assert_woken(connection, changed, [run.id for run in due])
    assert [_get(connection, run.id) for run in untouched] == untouched


@pytest.mark.parametrize(
    "deadline",
    [
        None,
        [],
        "invalid",
        {},
        True,
    ],
)
def test_children_overdue_leaves_malformed_deadline_untouched(
    job_connection: psycopg.Connection[Any], deadline: Any
) -> None:
    connection = job_connection
    run = _run(connection, wake={**CHILDREN, "deadline": deadline})
    assert sweep_runs.wake_children_overdue(connection, now=NOW, limit=10) == []
    assert _get(connection, run.id) == run


def test_fail_dead_leases_leaves_live_and_other_states_untouched(
    job_connection: psycopg.Connection[Any],
) -> None:
    connection = job_connection
    dead = _run(connection, "running")
    fixtures.seed_run_fields(connection, dead.id, lease_until=PAST)
    requested = _run(connection, "running")
    assert state_runs.cancel(connection, requested.id) == "cancel_requested"
    fixtures.seed_run_fields(connection, requested.id, lease_until=PAST)
    untouched = [
        _run(connection, "running"),
        _get(connection, requested.id),
        _run(connection, "queued"),
    ]
    changed = sweep_runs.fail_dead_leases(
        connection, now=NOW, limit=20, error="expired"
    )
    assert len(changed) == 1 and changed[0] == _get(connection, dead.id)
    assert changed[0].state == "failed" and changed[0].error == "expired"
    assert changed[0].lease_until is None and changed[0].finished_at is not None
    assert [_get(connection, run.id) for run in untouched] == untouched


@pytest.mark.parametrize("action", ["close", "wake"])
def test_predicate_keeps_runs_and_limit_bounds_changes_across_pages(
    job_connection: psycopg.Connection[Any], action: str
) -> None:
    connection = job_connection
    runs = [_run(connection, wake=CHILDREN) for _ in range(5)]
    where = jobrun.Where(states=["waiting_children"])
    if action == "close":
        changed = sweep_runs.close_runs(
            connection,
            where,
            "failed",
            error="stopped",
            limit=3,
            keep=lambda run: run.id == runs[0].id,
        )
        assert all(run.state == "failed" and run.error == "stopped" for run in changed)
    else:
        changed = sweep_runs.wake_runs(
            connection, where, limit=3, ready=lambda run: run.id != runs[0].id
        )
        _assert_woken(connection, changed, [run.id for run in runs[1:4]])
    assert [run.id for run in changed] == [run.id for run in runs[1:4]]
    assert changed == [_get(connection, run.id) for run in changed]
    assert _get(connection, runs[0].id) == runs[0]
    assert _get(connection, runs[4].id) == runs[4]


@pytest.mark.parametrize("action", ["close", "wake"])
@pytest.mark.parametrize("refusal", ["predicate", "transition"])
def test_sweep_pages_past_a_full_page_of_refused_runs(
    job_connection: psycopg.Connection[Any], action: str, refusal: str
) -> None:
    connection = job_connection
    limit = 3
    refused = [
        _run(
            connection,
            "running" if refusal == "transition" else "waiting_children",
            wake=CHILDREN,
        )
        for _ in range(limit)
    ]
    eligible = _run(connection, wake=CHILDREN)
    where = jobrun.Where(ids=[run.id for run in [*refused, eligible]])
    if action == "close":
        changed = sweep_runs.close_runs(
            connection,
            where,
            "failed",
            error=None,
            limit=limit,
            keep=(lambda run: run.id != eligible.id)
            if refusal == "predicate"
            else None,
        )
        assert [run.id for run in changed] == [eligible.id]
        assert changed[0] == _get(connection, eligible.id)
        assert changed[0].state == "failed"
    else:
        changed = sweep_runs.wake_runs(
            connection,
            where,
            limit=limit,
            ready=(lambda run: run.id == eligible.id)
            if refusal == "predicate"
            else None,
        )
        _assert_woken(connection, changed, [eligible.id])
    assert [_get(connection, run.id) for run in refused] == refused


@pytest.mark.parametrize("action", ["close", "wake"])
def test_sweep_stops_after_twenty_picks_and_warns(
    job_connection: psycopg.Connection[Any],
    action: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection = job_connection
    refused = [_run(connection, wake=CHILDREN) for _ in range(20)]
    eligible = _run(connection, wake=CHILDREN)
    where = jobrun.Where(states=["waiting_children"])
    pick = jobrun.pick
    picked: list[int] = []

    def track_pick(
        conn: psycopg.Connection[Any], predicate: jobrun.Where, *, limit: int
    ) -> list[jobrun.Run]:
        page = pick(conn, predicate, limit=limit)
        picked.extend(run.id for run in page)
        return page

    monkeypatch.setattr(jobrun, "pick", track_pick)
    with caplog.at_level(logging.WARNING, logger=sweep_runs.__name__):
        if action == "close":
            changed = sweep_runs.close_runs(
                connection,
                where,
                "failed",
                error=None,
                limit=1,
                keep=lambda run: run.id != eligible.id,
            )
        else:
            changed = sweep_runs.wake_runs(
                connection, where, limit=1, ready=lambda run: run.id == eligible.id
            )
    assert changed == []
    assert picked == [run.id for run in refused]
    assert [_get(connection, run.id) for run in [*refused, eligible]] == [
        *refused,
        eligible,
    ]
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == sweep_runs.__name__ and record.levelno == logging.WARNING
    ] == [f"{action}_runs stopped after 20 picks"]


@pytest.mark.parametrize("action", ["due", "children", "overdue", "leases"])
def test_sweep_limit_returns_oldest_matching_runs(
    job_connection: psycopg.Connection[Any], action: str
) -> None:
    connection = job_connection
    child = _run(connection, "succeeded")
    runs = []
    for _ in range(3):
        if action == "due":
            run = _run(connection, "waiting_time", wake={"kind": "at_time"})
        elif action == "children":
            run = _run(
                connection,
                wake={
                    "kind": "children_done",
                    "payload": {"child_job_ids": [child.id]},
                },
            )
        elif action == "overdue":
            run = _run(connection, wake={**CHILDREN, "deadline": 0})
        else:
            run = _run(connection, "running")
            fixtures.seed_run_fields(connection, run.id, lease_until=PAST)
            run = _get(connection, run.id)
        runs.append(run)
    if action == "due":
        changed = sweep_runs.wake_due(connection, now=NOW, limit=2)
    elif action == "children":
        changed = sweep_runs.wake_children_done(connection, now=NOW, limit=2)
    elif action == "overdue":
        changed = sweep_runs.wake_children_overdue(connection, now=NOW, limit=2)
    else:
        changed = sweep_runs.fail_dead_leases(
            connection, now=NOW, limit=2, error="expired"
        )
    assert [run.id for run in changed] == [runs[0].id, runs[1].id]
    assert changed == [_get(connection, run.id) for run in changed]
    assert all(
        run.state == ("failed" if action == "leases" else "queued") for run in changed
    )
    assert _get(connection, runs[2].id) == runs[2]


def test_refused_transitions_are_omitted_and_force_reaches_close(
    job_connection: psycopg.Connection[Any],
) -> None:
    connection = job_connection
    live = _run(connection, "running")
    terminal = _run(connection, "succeeded")
    where = jobrun.Where(ids=[live.id, terminal.id])
    assert sweep_runs.wake_runs(connection, where, limit=10) == []
    assert (
        sweep_runs.close_runs(connection, where, "failed", error=None, limit=10) == []
    )
    assert _get(connection, live.id) == live
    assert _get(connection, terminal.id) == terminal
    changed = sweep_runs.close_runs(
        connection, where, "failed", error="forced", limit=10, force=True
    )
    assert [run.id for run in changed] == [live.id]
    assert changed[0] == _get(connection, live.id)
    assert changed[0].state == "failed" and changed[0].error == "forced"
    assert _get(connection, terminal.id) == terminal


@pytest.mark.parametrize("action", ["close", "wake"])
def test_sweep_skips_a_locked_oldest_run_without_waiting(
    job_database: Any, job_connection: psycopg.Connection[Any], action: str
) -> None:
    connection = job_connection
    runs = [
        _run(connection, "waiting_time", wake={"kind": "at_time"}) for _ in range(3)
    ]
    connection.commit()
    with (
        job_database.connect() as locker,
        job_database.connect(lock_timeout=100) as worker,
    ):
        assert jobrun.hold(locker, runs[0].id) == runs[0]
        if action == "close":
            changed = sweep_runs.close_runs(
                worker,
                jobrun.Where(states=["waiting_time"]),
                "failed",
                error=None,
                limit=1,
            )
            assert len(changed) == 1 and changed[0].state == "failed"
        else:
            changed = sweep_runs.wake_due(worker, now=NOW, limit=1)
            _assert_woken(worker, changed, [runs[1].id])
        assert [run.id for run in changed] == [runs[1].id]
        assert changed == [_get(worker, runs[1].id)]
        assert _get(worker, runs[0].id) == runs[0]
        assert _get(worker, runs[2].id) == runs[2]
        assert jobrun.try_hold(locker, runs[1].id) is None
        worker.rollback()
    assert [_get(connection, run.id) for run in runs] == runs


@pytest.mark.parametrize("action", ["close", "wake"])
def test_zero_limit_changes_nothing(
    job_connection: psycopg.Connection[Any], action: str
) -> None:
    connection = job_connection
    run = _run(connection, wake=CHILDREN)
    where = jobrun.Where(ids=[run.id])
    if action == "close":
        assert (
            sweep_runs.close_runs(connection, where, "failed", error=None, limit=0)
            == []
        )
    else:
        assert sweep_runs.wake_runs(connection, where, limit=0) == []
    assert _get(connection, run.id) == run
