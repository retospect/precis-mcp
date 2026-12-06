"""Reclaim verdicts and re-adoptions over real job.run claims and events."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Holder

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers.executors._common import MAX_ATTEMPTS
from precis.workers.reclaim_guard import Churn, churn, poisoned, readopt

job_database = fixtures.job_database
job_connection = fixtures.job_connection
PAST = datetime(2000, 1, 1, tzinfo=UTC)
HOLDER = Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)
CAP = 3
FOUND = "detached compute pid=123 alive"


def _get(connection: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(connection, number)
    assert run is not None
    return run


def _running(connection: psycopg.Connection[Any]) -> jobrun.Run:
    number, created = jobrun.put(
        connection, "demo", "lane", "writer", due_at=PAST, data={"keep": True}
    )
    assert created
    run = jobrun.take(connection, number, HOLDER, LEASE)
    assert run is not None and run.reclaims == 0
    return run


def _reclaim(
    connection: psycopg.Connection[Any], run: jobrun.Run, *, restart: bool = False
) -> jobrun.Run:
    holder = run.claimed_by
    assert holder is not None
    if restart:
        holder = Holder("maple", "worker", holder.boot + "-next")
        fixtures.seed_holder_beat(connection, holder)
    else:
        fixtures.seed_run_fields(connection, run.id, lease_until=PAST)
    taken = jobrun.take(connection, run.id, holder, LEASE)
    assert taken is not None and taken.reclaims == run.reclaims + 1
    return taken


def test_a_run_restarted_with_live_compute_each_time_is_never_given_up_on(
    job_connection: psycopg.Connection[Any],
) -> None:
    run = _running(job_connection)
    for reclaim in range(1, CAP + 3):
        run = _reclaim(job_connection, run, restart=True)
        assert readopt(job_connection, run.id, actor="writer", found=FOUND)
        run = _get(job_connection, run.id)
        assert churn(run) == Churn(reclaim, 0)
        assert poisoned(job_connection, run, cap=CAP) is None


@pytest.mark.parametrize("cap", [None, CAP])
def test_a_run_without_readoption_is_given_up_on_at_exactly_the_cap_th_reclaim(
    job_connection: psycopg.Connection[Any], cap: int | None
) -> None:
    limit = MAX_ATTEMPTS if cap is None else cap
    run = _running(job_connection)
    assert poisoned(job_connection, run, cap=cap) is None
    for reclaim in range(1, limit + 1):
        run = _reclaim(job_connection, run)
        assert churn(run) == Churn(reclaim, reclaim)
        reason = poisoned(job_connection, run, cap=cap)
        if reclaim < limit:
            assert reason is None
        else:
            assert reason == (
                f"runner: reached {limit} run attempts (crash-loop guard; "
                "last reclaim: lease expiry) — failing"
            )


def test_a_mixed_run_is_given_up_on_when_counted_reclaims_reach_the_cap(
    job_connection: psycopg.Connection[Any],
) -> None:
    # Re-adopt, crash, re-adopt, crash, crash: the fifth reclaim reaches cap 3.
    run = _running(job_connection)
    counted = 0
    for reclaim, adopted in enumerate((True, False, True, False, False), start=1):
        run = _reclaim(job_connection, run, restart=adopted)
        if adopted:
            assert readopt(job_connection, run.id, actor="writer", found=FOUND)
            run = _get(job_connection, run.id)
        else:
            counted += 1
        assert churn(run) == Churn(reclaim, counted)
        reason = poisoned(job_connection, run, cap=CAP)
        assert (reason is not None) == (reclaim == 5)


def test_a_second_readoption_of_the_same_reclaim_writes_nothing(
    job_connection: psycopg.Connection[Any],
) -> None:
    run = _reclaim(job_connection, _running(job_connection))
    assert readopt(job_connection, run.id, actor="writer", found=FOUND)
    stored = _get(job_connection, run.id)
    history = jobrun.history(job_connection, [run.id])
    assert len([event for event in history if event.event == "job.readopted"]) == 1
    assert not readopt(job_connection, run.id, actor="editor", found="found again")
    assert _get(job_connection, run.id) == stored
    assert jobrun.history(job_connection, [run.id]) == history


def test_the_next_reclaim_can_be_readopted_once_more(
    job_connection: psycopg.Connection[Any],
) -> None:
    run = _reclaim(job_connection, _running(job_connection))
    assert readopt(job_connection, run.id, actor="writer", found=FOUND)
    run = _reclaim(job_connection, _get(job_connection, run.id))
    assert run.reclaims == 2
    assert run.data == {"keep": True, "readopted": 1, "readopted_reclaim": 1}
    assert readopt(job_connection, run.id, actor="writer", found=FOUND)
    run = _get(job_connection, run.id)
    assert run.data == {"keep": True, "readopted": 2, "readopted_reclaim": 2}
    assert churn(run) == Churn(2, 0)
    events = jobrun.history(job_connection, [run.id], names=("job.readopted",))
    assert [event.payload["reclaim"] for event in events] == [1, 2]


@pytest.mark.parametrize(
    "state",
    ["never-reclaimed", "yielded", "failed", "parked", "cancel_requested", "gone"],
)
def test_readoption_of_an_unreclaimed_nonrunning_or_gone_run_writes_nothing(
    job_connection: psycopg.Connection[Any], state: str
) -> None:
    run = _running(job_connection)
    if state != "never-reclaimed":
        run = _reclaim(job_connection, run)
    assert run.claimed_by is not None
    if state == "yielded":
        assert jobrun.yield_run(job_connection, run.id, run.claimed_by)
    elif state == "failed":
        assert jobrun.finish(job_connection, run.id, run.claimed_by, "failed")
    elif state == "parked":
        assert jobrun.wait(job_connection, run.id, run.claimed_by, "parked")
    elif state == "cancel_requested":
        assert jobrun.cancel(job_connection, run.id) == "cancel_requested"
    number = -1 if state == "gone" else run.id
    before = jobrun.get(job_connection, number)
    history = jobrun.history(job_connection, [number])
    assert not readopt(job_connection, number, actor="writer", found=FOUND)
    assert jobrun.get(job_connection, number) == before
    assert jobrun.history(job_connection, [number]) == history


@pytest.mark.parametrize(
    ("counter", "expected"),
    [(99, 0), (-1, 2), ("1", 2), (True, 2), (False, 2), (1.5, 2), (None, 2), (1, 1)],
)
def test_scratch_counters_are_defensive_and_readoption_never_exceeds_reclaims(
    job_connection: psycopg.Connection[Any], counter: Any, expected: int
) -> None:
    run = _running(job_connection)
    run = _reclaim(job_connection, _reclaim(job_connection, run))
    assert jobrun.data_put(job_connection, run.id, {"readopted": counter})
    run = _get(job_connection, run.id)
    assert churn(run) == Churn(2, expected)
    assert 0 <= churn(run).counted <= run.reclaims
    assert readopt(job_connection, run.id, actor="writer", found=FOUND)
    stored = _get(job_connection, run.id)
    assert stored.data == {
        "keep": True,
        "readopted": min(3 - expected, 2),
        "readopted_reclaim": 2,
    }
    assert churn(stored) == Churn(2, max(expected - 1, 0))


@pytest.mark.parametrize("commit", [False, True])
def test_the_counter_and_readoption_event_commit_or_roll_back_together(
    job_connection: psycopg.Connection[Any],
    job_database: fixtures._Database,
    commit: bool,
) -> None:
    run = _reclaim(job_connection, _running(job_connection))
    job_connection.commit()
    found = "parked detached job (retry after 2099-01-01T00:00Z)"
    assert readopt(job_connection, run.id, actor="editor", found=found)
    with job_database.connect() as observer:
        assert _get(observer, run.id).data == {"keep": True}
        assert not jobrun.history(observer, [run.id], names=("job.readopted",))
    if commit:
        job_connection.commit()
    else:
        job_connection.rollback()
    with job_database.connect() as observer:
        stored = _get(observer, run.id)
        events = jobrun.history(observer, [run.id], names=("job.readopted",))
        if commit:
            assert stored.data == {
                "keep": True,
                "readopted": 1,
                "readopted_reclaim": 1,
            }
            assert len(events) == 1
            assert events[0].actor == "editor"
            assert events[0].payload == {"reclaim": 1, "found": found}
        else:
            assert stored.data == {"keep": True}
            assert events == []


@pytest.mark.parametrize("restart", [False, True])
def test_the_reason_names_the_newest_reclaim_cause_even_after_other_events(
    job_connection: psycopg.Connection[Any], restart: bool
) -> None:
    run = _reclaim(job_connection, _running(job_connection), restart=not restart)
    run = _reclaim(job_connection, run, restart=restart)
    assert readopt(job_connection, run.id, actor="writer", found=FOUND)
    run = _get(job_connection, run.id)
    before = jobrun.history(job_connection, [run.id])
    reason = poisoned(job_connection, run, cap=1)
    cause = "worker restart" if restart else "lease expiry"
    assert reason == (
        "runner: reached 1 run attempts (crash-loop guard; "
        f"last reclaim: {cause}) — failing"
    )
    assert _get(job_connection, run.id) == run
    assert jobrun.history(job_connection, [run.id]) == before


@pytest.mark.parametrize(
    "payload", [None, {}, {"why": "future-cause"}, {"why": ["lease-expired"]}, "bad"]
)
def test_the_reason_is_unknown_for_an_unrecognized_reclaim_event(
    job_connection: psycopg.Connection[Any], payload: Any
) -> None:
    run = _reclaim(job_connection, _running(job_connection))
    jobrun.event(job_connection, run.id, "job.reclaimed", "writer", payload)
    assert poisoned(job_connection, run, cap=1) == (
        "runner: reached 1 run attempts (crash-loop guard; "
        "last reclaim: unknown) — failing"
    )


def test_the_reason_is_unknown_when_no_reclaim_event_exists(
    job_connection: psycopg.Connection[Any],
) -> None:
    run = _running(job_connection)
    assert jobrun.history(job_connection, [run.id], names=("job.reclaimed",)) == []
    assert poisoned(job_connection, run, cap=0) == (
        "runner: reached 0 run attempts (crash-loop guard; "
        "last reclaim: unknown) — failing"
    )


def test_poisoned_reads_no_event_until_it_gives_up(
    job_connection: psycopg.Connection[Any],
) -> None:
    run = _running(job_connection)
    forbidden = Mock(spec=psycopg.Connection)
    forbidden.execute.side_effect = AssertionError("unexpected database read")
    assert poisoned(forbidden, run, cap=CAP) is None
    for _ in range(CAP - 1):
        run = _reclaim(job_connection, run)
        assert poisoned(forbidden, run, cap=CAP) is None
    run = _reclaim(job_connection, run)
    assert readopt(job_connection, run.id, actor="writer", found=FOUND)
    assert poisoned(forbidden, _get(job_connection, run.id), cap=CAP) is None
    forbidden.execute.assert_not_called()
