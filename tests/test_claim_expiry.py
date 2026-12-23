"""Lease fencing for the original holder of a hard-expired claim, before any reclaim."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import psycopg
from mcp_dispatch_pg import Holder

from precis import jobrun
from precis.testing import jobrun as fixtures

job_database = fixtures.job_database
job_connection = fixtures.job_connection

HOLDER = Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)
HARD_EXPIRED = timedelta(hours=-1)
RESERVED = {"host": "maple", "slots": {"cpu": 1}}


def _get(connection: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(connection, number)
    assert run is not None
    return run


def _claimed(
    connection: psycopg.Connection[Any], lease: timedelta, job_type: str = "coding"
) -> jobrun.Run:
    number, created = jobrun.put(connection, job_type, "lane", "writer", thing=True)
    assert created
    assert jobrun.take(connection, number, HOLDER, LEASE, reserved=RESERVED) is not None
    if lease == HARD_EXPIRED:
        fixtures.seed_run_fields(
            connection, number, lease_until=datetime(2000, 1, 1, tzinfo=UTC)
        )
    run = _get(connection, number)
    assert run.state == "running" and run.claimed_by == HOLDER
    return run


def _lease_is(
    connection: psycopg.Connection[Any], number: int, lease: Literal["live", "dead"]
) -> bool:
    where = jobrun.Where(ids=[number], lease=lease)
    return [run.id for run in jobrun.runs(connection, where)] == [number]


def _results(connection: psycopg.Connection[Any]) -> int:
    row = connection.execute(
        "SELECT count(*) FROM core.record WHERE type = 'job_result'"
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_original_holder_cannot_renew_a_hard_expired_claim_before_reclaim(
    job_connection: psycopg.Connection[Any],
) -> None:
    """Renewal by the holder of a long-expired lease fails and leaves the run unchanged and dead."""
    run = _claimed(job_connection, HARD_EXPIRED)
    assert _lease_is(job_connection, run.id, "dead")
    assert jobrun.renew(job_connection, run.id, HOLDER, LEASE) is False
    assert _get(job_connection, run.id) == run
    assert _lease_is(job_connection, run.id, "dead")


def test_original_holder_cannot_write_a_stale_result_before_reclaim(
    job_connection: psycopg.Connection[Any],
) -> None:
    """The holder of a long-expired lease writes no result record and leaves the run unchanged."""
    run = _claimed(job_connection, HARD_EXPIRED)
    assert _lease_is(job_connection, run.id, "dead")
    stale = jobrun.result(
        job_connection, run.id, HOLDER, "job_result", "writer", title="stale"
    )
    assert stale is None and _results(job_connection) == 0
    assert _get(job_connection, run.id) == run


def test_unexpired_claim_of_the_same_holder_still_renews_and_writes_a_result(
    job_connection: psycopg.Connection[Any],
) -> None:
    """A live lease renews and records one result while the expired claim stays invalid."""
    expired = _claimed(job_connection, HARD_EXPIRED, "coding")
    live = _claimed(job_connection, LEASE, "simulation")
    assert _lease_is(job_connection, live.id, "live")
    assert jobrun.renew(job_connection, live.id, HOLDER, 2 * LEASE) is True
    renewed = _get(job_connection, live.id)
    assert live.lease_until is not None and renewed.lease_until is not None
    assert renewed.lease_until > live.lease_until
    assert replace(renewed, lease_until=live.lease_until) == live
    fresh = jobrun.result(
        job_connection, live.id, HOLDER, "job_result", "writer", title="fresh"
    )
    assert fresh is not None and _results(job_connection) == 1
    assert _get(job_connection, expired.id) == expired
    assert _lease_is(job_connection, expired.id, "dead")
