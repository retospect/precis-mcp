"""Lane service accounting over unbounded sets of module-created runs."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Holder

from precis import jobrun as api
from precis.testing import jobrun as fixtures
from precis.workers.claim_order import lane

job_database = fixtures.job_database
job_connection = fixtures.job_connection
HOLDER = Holder("host-a", "worker", "first")
OTHER = Holder("host-b", "worker", "first")
LEASE = timedelta(minutes=5)
WINDOW = timedelta(seconds=60)


def _running(
    connection: psycopg.Connection[Any],
    *,
    holder: Holder = HOLDER,
    executor: str = "example",
    **values: Any,
) -> api.Run:
    number, created = api.put(
        connection, values.pop("job_type", "example"), executor, "writer", **values
    )
    assert created
    run = api.take(connection, number, holder, LEASE)
    assert run is not None
    assert run.served_host == holder.host
    assert run.served_until is None
    return run


def _get(connection: psycopg.Connection[Any], number: int) -> api.Run:
    run = api.get(connection, number)
    assert run is not None
    return run


def _now(connection: psycopg.Connection[Any]) -> datetime:
    row = connection.execute("SELECT pg_catalog.now()").fetchone()
    assert row is not None
    value: datetime = row[0]
    return value


def _seconds(
    connection: psycopg.Connection[Any], since: datetime, host: str = HOLDER.host
) -> dict[str, float]:
    return dict(
        connection.execute(
            "SELECT lane, seconds FROM job.lane_seconds(%s, %s, %s)",
            ("example", host, since),
        ).fetchall()
    )


@pytest.mark.parametrize("start_age,expected", [(120, 40.0), (30, 10.0)])
def test_finished_service_is_clipped_to_the_window_and_finish(
    job_connection: psycopg.Connection[Any], start_age: int, expected: float
) -> None:
    run = _running(job_connection)
    assert api.finish(job_connection, run.id, HOLDER, "succeeded")
    finished = _get(job_connection, run.id)
    assert finished.served_host == HOLDER.host
    assert finished.served_until == finished.finished_at
    assert finished.served_until is not None
    now = _now(job_connection)
    fixtures.seed_run_fields(
        job_connection,
        run.id,
        started_at=now - timedelta(seconds=start_age),
        finished_at=now - timedelta(seconds=20),
        served_until=now - timedelta(seconds=20),
    )
    assert _seconds(job_connection, now - WINDOW) == {"example": expected}


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_live_service_counts_to_now_including_cancellation_requests(
    job_connection: psycopg.Connection[Any], cancel_requested: bool
) -> None:
    run = _running(job_connection)
    now = _now(job_connection)
    fixtures.seed_run_fields(
        job_connection, run.id, started_at=now - timedelta(seconds=90)
    )
    if cancel_requested:
        assert api.cancel(job_connection, run.id) == "cancel_requested"
    assert _get(job_connection, run.id).served_until is None
    assert _seconds(job_connection, now - WINDOW) == {"example": 60.0}


def test_wrapper_uses_the_database_window_for_running_service(
    job_connection: psycopg.Connection[Any],
) -> None:
    run = _running(job_connection)
    fixtures.seed_run_fields(
        job_connection, run.id, started_at=_now(job_connection) - timedelta(seconds=90)
    )
    # The wrapper's cutoff is statement time; now() remains transaction time.
    before = job_connection.execute(
        "SELECT pg_catalog.statement_timestamp()"
    ).fetchone()
    actual = api.lane_seconds(job_connection, "example", HOLDER.host, WINDOW)
    after = job_connection.execute("SELECT pg_catalog.statement_timestamp()").fetchone()
    assert before is not None and after is not None
    now = _now(job_connection)
    assert (now - after[0] + WINDOW).total_seconds() <= actual["example"]
    assert actual["example"] <= (now - before[0] + WINDOW).total_seconds()


def test_yield_stops_service_and_retake_charges_the_first_start_to_the_new_host(
    job_connection: psycopg.Connection[Any],
) -> None:
    run = _running(job_connection)
    now = _now(job_connection)
    start = now - timedelta(seconds=120)
    fixtures.seed_run_fields(job_connection, run.id, started_at=start)
    assert api.yield_run(job_connection, run.id, HOLDER)
    yielded = _get(job_connection, run.id)
    assert yielded.claimed_by is None
    assert yielded.served_host == HOLDER.host
    assert yielded.served_until == yielded.queued_at
    assert yielded.served_until is not None
    fixtures.seed_run_fields(
        job_connection, run.id, served_until=now - timedelta(seconds=20)
    )
    assert _seconds(job_connection, now - WINDOW) == {"example": 40.0}
    resumed = api.take(job_connection, run.id, OTHER, LEASE)
    assert resumed is not None
    assert resumed.started_at == start
    assert resumed.served_host == OTHER.host
    assert resumed.served_until is None
    assert _seconds(job_connection, now - WINDOW) == {}
    assert _seconds(job_connection, now - timedelta(seconds=180), OTHER.host) == {
        "example": 120.0
    }


@pytest.mark.parametrize(
    "state",
    [
        "waiting_children",
        "waiting_time",
        "waiting_ask_user",
        "waiting_manual_kick",
        "parked",
    ],
)
def test_wait_stops_service_and_retains_the_served_host(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    run = _running(job_connection)
    now = _now(job_connection)
    start = now - timedelta(seconds=120)
    fixtures.seed_run_fields(job_connection, run.id, started_at=start)
    assert api.wait(job_connection, run.id, HOLDER, state)
    parked = _get(job_connection, run.id)
    assert parked.claimed_by is None
    assert parked.served_host == HOLDER.host
    assert parked.served_until is not None
    assert run.claimed_at is not None
    assert parked.served_until >= run.claimed_at
    fixtures.seed_run_fields(
        job_connection, run.id, served_until=now - timedelta(seconds=20)
    )
    assert _seconds(job_connection, now - WINDOW) == {"example": 40.0}
    assert api.wake(job_connection, run.id)
    assert _seconds(job_connection, now - WINDOW) == {"example": 40.0}
    resumed = api.take(job_connection, run.id, HOLDER, LEASE)
    assert resumed is not None
    assert resumed.started_at == start and resumed.served_until is None


def test_other_hosts_executors_old_finishes_and_untaken_runs_are_excluded(
    job_connection: psycopg.Connection[Any],
) -> None:
    now = _now(job_connection)
    cases: tuple[dict[str, Any], ...] = ({"holder": OTHER}, {"executor": "other"}, {})
    for values in cases:
        run = _running(job_connection, **values)
        assert api.finish(
            job_connection, run.id, values.get("holder", HOLDER), "succeeded"
        )
        fixtures.seed_run_fields(
            job_connection,
            run.id,
            started_at=now - timedelta(seconds=120),
            served_until=now - (timedelta(seconds=10) if values else WINDOW),
        )
    api.put(job_connection, "untaken", "example", "writer")
    assert _seconds(job_connection, now - WINDOW) == {}
    assert api.lane_seconds(job_connection, "missing", HOLDER.host, WINDOW) == {}


@pytest.mark.parametrize("cancel_requested", [False, True])
def test_close_stamps_the_stop_time_of_a_live_run(
    job_connection: psycopg.Connection[Any], cancel_requested: bool
) -> None:
    run = _running(job_connection)
    if cancel_requested:
        assert api.cancel(job_connection, run.id) == "cancel_requested"
    assert api.close(job_connection, run.id, "cancelled", force=True)
    closed = _get(job_connection, run.id)
    assert closed.served_host == HOLDER.host
    assert closed.served_until == closed.finished_at
    assert closed.served_until is not None


@pytest.mark.parametrize("state", ["yielded", "parked"])
def test_close_preserves_the_stop_time_of_previously_released_work(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    run = _running(job_connection)
    if state == "yielded":
        assert api.yield_run(job_connection, run.id, HOLDER)
    else:
        assert api.wait(job_connection, run.id, HOLDER, state)
    now = _now(job_connection)
    stopped = now - timedelta(seconds=20)
    fixtures.seed_run_fields(
        job_connection,
        run.id,
        started_at=now - timedelta(seconds=120),
        served_until=stopped,
    )
    assert api.close(job_connection, run.id, "cancelled")
    assert _get(job_connection, run.id).served_until == stopped
    assert _seconds(job_connection, now - WINDOW) == {"example": 40.0}


@pytest.mark.parametrize(
    "share_key,params,expected",
    [
        ("shared", {"pass": "ignored"}, "shared"),
        (None, {}, "example"),
        ("", {}, "example"),
        (None, {"pass": "scan"}, "example:scan"),
        ("", {"pass": "scan"}, "example:scan"),
        (None, {"pass": None}, "example"),
        (None, {"pass": ""}, "example:"),
        (None, {"pass": 2}, "example:2"),
    ],
)
def test_sql_lane_keys_agree_with_claim_order_on_the_same_runs(
    job_connection: psycopg.Connection[Any],
    share_key: str | None,
    params: dict[str, Any],
    expected: str,
) -> None:
    run = _running(job_connection, share_key=share_key, params=params)
    now = _now(job_connection)
    fixtures.seed_run_fields(
        job_connection, run.id, started_at=now - timedelta(seconds=30)
    )
    assert lane(run) == expected
    assert _seconds(job_connection, now - WINDOW) == {lane(run): 30.0}


@pytest.mark.parametrize(
    "start_offset,stop_offset,expected", [(-30, 20, 30.0), (20, 30, 0.0)]
)
def test_service_is_capped_at_now_and_cannot_be_negative(
    job_connection: psycopg.Connection[Any],
    start_offset: int,
    stop_offset: int,
    expected: float,
) -> None:
    run = _running(job_connection)
    assert api.finish(job_connection, run.id, HOLDER, "succeeded")
    now = _now(job_connection)
    fixtures.seed_run_fields(
        job_connection,
        run.id,
        started_at=now + timedelta(seconds=start_offset),
        served_until=now + timedelta(seconds=stop_offset),
    )
    assert _seconds(job_connection, now - WINDOW) == {"example": expected}


def test_a_thousand_runs_in_one_lane_are_summed_without_a_listing_limit(
    job_connection: psycopg.Connection[Any],
) -> None:
    numbers = []
    for _ in range(1000):
        run = _running(job_connection, share_key="shared")
        assert api.finish(job_connection, run.id, HOLDER, "succeeded")
        numbers.append(run.id)
    now = _now(job_connection)
    job_connection.execute(
        "UPDATE job.run SET started_at = %s, served_until = %s WHERE id = ANY(%s::bigint[])",
        (now - timedelta(seconds=20), now - timedelta(seconds=12.5), numbers),
    )
    assert _seconds(job_connection, now - WINDOW) == {"shared": 7500.0}


class _Statements:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, query: str, values: tuple[Any, ...]) -> _Statements:
        self.calls.append((query, values))
        return self

    def fetchall(self) -> list[tuple[str, float]]:
        return [("shared", 7.5), ("example:scan", 12.0)]


def test_wrapper_sends_one_parameterized_statement_without_a_transaction_api() -> None:
    connection: Any = _Statements()
    literal = "literal'; SELECT anything --"
    assert api.lane_seconds(connection, literal, literal, WINDOW) == {
        "shared": 7.5,
        "example:scan": 12.0,
    }
    assert len(connection.calls) == 1
    query, values = connection.calls[0]
    assert "pg_catalog.statement_timestamp() - %s::interval" in query
    assert literal not in query
    assert values == (literal, literal, WINDOW)
