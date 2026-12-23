"""Run state changes and reservation refunds share the caller's transaction."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers import state_runs

job_database = fixtures.job_database
job_connection = fixtures.job_connection
HOLDER = jobrun.Holder("maple", "worker", "first")
OTHER = jobrun.Holder("maple", "worker", "second")
LEASE = timedelta(hours=1)
PAST = datetime(2000, 1, 1, tzinfo=UTC)
DUE = datetime(2099, 1, 1, tzinfo=UTC)
WAITING = (
    "waiting_children",
    "waiting_time",
    "waiting_ask_user",
    "waiting_manual_kick",
    "parked",
)
RESERVED = {"host": "maple", "slots": {"cpu": 2, "mem_mb": 3}}
HELD = {"cpu": 2, "mem_mb": 1}
REFUNDED = {"cpu": 4, "mem_mb": 4}


@pytest.fixture
def connection(job_connection: psycopg.Connection[Any]) -> psycopg.Connection[Any]:
    job_connection.execute(
        "CREATE TEMP TABLE resource_slots (host text, resource text, "
        "capacity int CHECK (capacity >= 0), free int, kind text DEFAULT 'hard', "
        "PRIMARY KEY (host, resource), CHECK (free <= capacity))"
    )
    for resource, free in HELD.items():
        job_connection.execute(
            "INSERT INTO resource_slots (host, resource, capacity, free) "
            "VALUES (%s, %s, %s, %s)",
            ("maple", resource, 10, free),
        )
    return job_connection


@pytest.fixture(autouse=True)
def measurements(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    take = Mock(return_value={"ru_maxrss_mb": None, "cpu_s": None})
    fold = Mock()
    monkeypatch.setattr(state_runs.job_footprint, "take", take)
    monkeypatch.setattr(state_runs.job_footprint, "fold", fold)
    return take, fold


def _get(connection: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(connection, number)
    assert run is not None
    return run


def _free(connection: psycopg.Connection[Any]) -> dict[str, int]:
    return dict(
        connection.execute(
            "SELECT resource, free FROM resource_slots WHERE host = %s", ("maple",)
        ).fetchall()
    )


def _run(
    connection: psycopg.Connection[Any],
    state: str = "running",
    *,
    reserved: Any = RESERVED,
) -> jobrun.Run:
    number, created = jobrun.put(connection, "demo", "lane", "writer", due_at=PAST)
    assert created
    assert jobrun.take(connection, number, HOLDER, LEASE, reserved=reserved) is not None
    if state in WAITING or state == "queued":
        assert jobrun.wait(
            connection, number, HOLDER, "parked" if state == "queued" else state
        )
        if state == "queued":
            assert jobrun.wake(connection, number)
    elif state == "yielded":
        assert jobrun.yield_run(connection, number, HOLDER)
    elif state in jobrun.TERMINAL:
        assert jobrun.finish(connection, number, HOLDER, state)
    else:
        assert state == "running"
    return _get(connection, number)


@pytest.mark.parametrize("state", jobrun.TERMINAL)
def test_finish_returns_the_ended_and_refunded_run(
    connection: psycopg.Connection[Any], state: str, measurements: tuple[Mock, Mock]
) -> None:
    run = _run(connection)
    ended = state_runs.finish(
        connection, run.id, run.claim, state, error="detail", summary="result"
    )
    assert ended == _get(connection, run.id)
    assert ended is not None
    assert ended.state == state
    assert ended.error == "detail" and ended.summary == "result"
    assert ended.finished_at is not None and ended.lease_until is None
    assert ended.reserved is None
    assert _free(connection) == REFUNDED
    measurements[0].assert_called_once_with(run.id)


@pytest.mark.parametrize(
    ("measured", "expected"),
    [
        (
            {"ru_maxrss_mb": 128.5, "cpu_s": 3.2, "extra": 9},
            {"ru_maxrss_mb": 128.5, "cpu_s": 3.2},
        ),
        ({"ru_maxrss_mb": None, "cpu_s": None}, None),
        ({"ru_maxrss_mb": 128.5, "cpu_s": None}, {"ru_maxrss_mb": 128.5}),
        ({"ru_maxrss_mb": None, "cpu_s": 0.0}, {"cpu_s": 0.0}),
        ({"ru_maxrss_mb": 0.0, "cpu_s": 0.0}, {"ru_maxrss_mb": 0.0, "cpu_s": 0.0}),
    ],
)
def test_finish_stores_only_measured_fields_and_records_memory_samples(
    connection: psycopg.Connection[Any],
    measurements: tuple[Mock, Mock],
    measured: dict[str, float | None],
    expected: dict[str, float] | None,
) -> None:
    run = _run(connection)

    def take(number: int) -> dict[str, float | None]:
        assert number == run.id and _get(connection, number) == run
        assert _free(connection) == HELD
        return measured

    measurements[0].side_effect = take
    ended = state_runs.finish(connection, run.id, run.claim, "succeeded")
    assert ended is not None and ended.footprint == expected
    assert _get(connection, run.id).footprint == expected
    rss = measured["ru_maxrss_mb"]
    if rss is None:
        assert jobrun.footprints(connection, "demo") == []
        assert jobrun.rss_p95(connection, "demo") is None
    else:
        assert jobrun.rss_p95(connection, "demo") == pytest.approx(rss)
        samples = jobrun.footprints(connection, "demo")
        assert len(samples) == 1 and samples[0].n == 1
    measurements[0].assert_called_once_with(run.id)


@pytest.mark.parametrize("action", ["finish", "give_back", "park"])
def test_another_holder_is_refused_after_dropping_its_local_measurement(
    connection: psycopg.Connection[Any],
    measurements: tuple[Mock, Mock],
    action: str,
) -> None:
    run = _run(connection)
    if action == "finish":
        assert (
            state_runs.finish(
                connection, run.id, replace(run.claim, holder=OTHER), "failed"
            )
            is None
        )
        measurements[0].assert_called_once_with(run.id)
    elif action == "give_back":
        assert (
            state_runs.give_back(connection, run.id, replace(run.claim, holder=OTHER))
            is False
        )
        measurements[1].assert_called_once_with(run.id)
    else:
        assert (
            state_runs.park(
                connection, run.id, replace(run.claim, holder=OTHER), "parked"
            )
            is False
        )
        measurements[1].assert_called_once_with(run.id)
    assert _get(connection, run.id) == run
    assert _free(connection) == HELD
    assert jobrun.footprints(connection, "demo") == []


def test_give_back_folds_before_yielding_and_refunds(
    connection: psycopg.Connection[Any], measurements: tuple[Mock, Mock]
) -> None:
    run = _run(connection)

    def fold(number: int) -> None:
        assert number == run.id and _get(connection, number) == run
        assert _free(connection) == HELD

    measurements[1].side_effect = fold
    assert state_runs.give_back(connection, run.id, run.claim, due_at=DUE) is True
    yielded = _get(connection, run.id)
    assert yielded.state == "yielded" and yielded.due_at == DUE
    assert yielded.claimed_by is None and yielded.reserved is None
    assert _free(connection) == REFUNDED
    measurements[1].assert_called_once_with(run.id)


@pytest.mark.parametrize("state", WAITING)
def test_park_folds_before_waiting_and_keeps_wake_and_due_time(
    connection: psycopg.Connection[Any], state: str, measurements: tuple[Mock, Mock]
) -> None:
    run = _run(connection)
    document = {"kind": "at_time", "payload": {"ts": DUE.isoformat()}}

    def fold(number: int) -> None:
        assert number == run.id and _get(connection, number) == run

    measurements[1].side_effect = fold
    assert (
        state_runs.park(connection, run.id, run.claim, state, wake=document, due_at=DUE)
        is True
    )
    parked = _get(connection, run.id)
    assert parked.state == state and parked.wake == document and parked.due_at == DUE
    assert parked.claimed_by is None and parked.reserved is None
    assert _free(connection) == REFUNDED
    measurements[1].assert_called_once_with(run.id)


@pytest.mark.parametrize("action", ["finish", "park", "close"])
def test_invalid_states_raise_from_the_module_without_refunding(
    connection: psycopg.Connection[Any], action: str, measurements: tuple[Mock, Mock]
) -> None:
    run = _run(connection)
    with pytest.raises(psycopg.errors.RaiseException), connection.transaction():
        if action == "finish":
            state_runs.finish(connection, run.id, run.claim, "queued")
        elif action == "park":
            state_runs.park(connection, run.id, run.claim, "succeeded")
        else:
            state_runs.close(connection, run.id, "running")
    assert _get(connection, run.id) == run
    assert _free(connection) == HELD
    if action == "finish":
        measurements[0].assert_called_once_with(run.id)
    elif action == "park":
        measurements[1].assert_called_once_with(run.id)


@pytest.mark.parametrize("state", WAITING)
def test_wake_requeues_waiting_work_without_touching_its_reservation(
    connection: psycopg.Connection[Any], state: str
) -> None:
    run = _run(connection, state)
    assert state_runs.wake(connection, run.id, due_at=DUE) is True
    queued = _get(connection, run.id)
    assert queued.state == "queued" and queued.wake is None and queued.due_at == DUE
    assert queued.reserved == RESERVED and _free(connection) == HELD


def test_wake_refuses_a_running_run(connection: psycopg.Connection[Any]) -> None:
    run = _run(connection)
    assert state_runs.wake(connection, run.id) is False
    assert _get(connection, run.id) == run and _free(connection) == HELD


def test_close_ends_queued_work_without_collecting_a_footprint(
    connection: psycopg.Connection[Any], measurements: tuple[Mock, Mock]
) -> None:
    run = _run(connection, "queued")
    ended = state_runs.close(
        connection, run.id, "failed", error="stopped", expect=("queued", "yielded")
    )
    assert ended is not None and ended == _get(connection, run.id)
    assert ended.state == "failed" and ended.error == "stopped"
    assert ended.reserved is None and ended.footprint is None
    assert _free(connection) == REFUNDED
    measurements[0].assert_not_called()
    measurements[1].assert_not_called()


def test_close_refuses_an_unexpected_state(connection: psycopg.Connection[Any]) -> None:
    run = _run(connection, "queued")
    assert state_runs.close(connection, run.id, "failed", expect=("yielded",)) is None
    assert _get(connection, run.id) == run and _free(connection) == HELD


def test_close_requires_force_for_a_live_lease(
    connection: psycopg.Connection[Any],
) -> None:
    run = _run(connection)
    assert state_runs.close(connection, run.id, "timed-out") is None
    assert _get(connection, run.id) == run and _free(connection) == HELD
    ended = state_runs.close(connection, run.id, "timed-out", force=True)
    assert ended is not None and ended == _get(connection, run.id)
    assert ended.state == "timed-out" and ended.reserved is None
    assert _free(connection) == REFUNDED


@pytest.mark.parametrize("state", ("queued", "yielded", *WAITING))
def test_cancel_refunds_unheld_work(
    connection: psycopg.Connection[Any], state: str
) -> None:
    run = _run(connection, state)
    assert state_runs.cancel(connection, run.id) == "cancelled"
    cancelled = _get(connection, run.id)
    assert cancelled.state == "cancelled" and cancelled.reserved is None
    assert _free(connection) == REFUNDED


def test_cancel_requests_a_running_holder_to_stop_without_refunding(
    connection: psycopg.Connection[Any],
) -> None:
    run = _run(connection)
    assert state_runs.cancel(connection, run.id) == "cancel_requested"
    requested = _get(connection, run.id)
    assert requested.state == "cancel_requested" and requested.reserved == RESERVED
    assert _free(connection) == HELD
    assert state_runs.cancel(connection, run.id) == "cancel_requested"
    assert _get(connection, run.id) == requested and _free(connection) == HELD


@pytest.mark.parametrize("state", jobrun.TERMINAL)
def test_cancel_returns_an_ended_runs_state(
    connection: psycopg.Connection[Any], state: str
) -> None:
    run = _run(connection, state, reserved=None)
    assert state_runs.cancel(connection, run.id) == state
    assert _get(connection, run.id) == run and _free(connection) == HELD


def test_two_refunds_return_the_same_reservation_only_once(
    connection: psycopg.Connection[Any],
) -> None:
    run = _run(connection, "queued")
    assert state_runs.cancel(connection, run.id) == "cancelled"
    assert _free(connection) == REFUNDED
    assert state_runs.cancel(connection, run.id) == "cancelled"
    assert _free(connection) == REFUNDED
    assert _get(connection, run.id).reserved is None


@pytest.mark.parametrize(
    "reserved",
    [
        None,
        "invalid",
        [],
        {},
        {"slots": {"cpu": 2}},
        {"host": "maple", "slots": {}},
        {"host": "maple", "slots": [2]},
    ],
)
def test_refund_clears_reservations_without_usable_slots(
    connection: psycopg.Connection[Any], reserved: Any
) -> None:
    run = _run(connection, reserved=reserved)
    ended = state_runs.finish(connection, run.id, run.claim, "succeeded")
    assert ended is not None and ended.reserved is None
    assert _free(connection) == HELD


@pytest.mark.parametrize("action", ["finish", "give_back", "park", "close", "cancel"])
def test_transition_and_refund_roll_back_together(
    connection: psycopg.Connection[Any], action: str
) -> None:
    run = _run(connection, "queued" if action in ("close", "cancel") else "running")
    with pytest.raises(RuntimeError, match="rollback"), connection.transaction():
        if action == "finish":
            assert (
                state_runs.finish(connection, run.id, run.claim, "succeeded")
                is not None
            )
        elif action == "give_back":
            assert state_runs.give_back(connection, run.id, run.claim)
        elif action == "park":
            assert state_runs.park(connection, run.id, run.claim, "parked")
        elif action == "close":
            assert state_runs.close(connection, run.id, "failed") is not None
        else:
            assert state_runs.cancel(connection, run.id) == "cancelled"
        assert _free(connection) == REFUNDED
        assert _get(connection, run.id).reserved is None
        raise RuntimeError("rollback")
    assert _get(connection, run.id) == run and _free(connection) == HELD
