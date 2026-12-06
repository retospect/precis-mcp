"""Run events may name the run's thing or its parent, with durable history."""

from datetime import timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis import jobrun
from precis.testing import jobrun as fixtures

job_database = fixtures.job_database
job_connection = fixtures.job_connection
pytestmark = pytest.mark.db


def test_event_accepts_thing_and_parent_and_refuses_other_records(
    job_connection: psycopg.Connection[Any],
) -> None:
    conn = job_connection
    content = Content(conn, actor="writer")
    parent = content.put("job", title="Parent")
    other = content.put("job", title="Other record")
    number, _ = jobrun.put(
        conn,
        "example",
        "worker",
        "writer",
        parent=parent.id,
        thing=True,
        origin="agent",
        title="Run thing",
    )
    run = jobrun.get(conn, number)
    assert run is not None and run.record is not None
    jobrun.event(conn, number, "on.thing", "writer", record=run.record)
    jobrun.event(
        conn, number, "job.attempt", "writer", {"run": number}, record=parent.id
    )
    jobrun.event(conn, number, "default.thing", "writer")
    events = jobrun.history(conn, [number])
    assert [(event.event, event.record) for event in events] == [
        ("on.thing", run.record),
        ("job.attempt", parent.id),
        ("default.thing", run.record),
    ]
    with pytest.raises(psycopg.Error, match="run thing or parent"), conn.transaction():
        jobrun.event(conn, number, "invalid.record", "writer", record=other.id)


def test_priority_accepts_waiting_and_running_but_refuses_ended_runs(
    job_connection: psycopg.Connection[Any],
) -> None:
    conn = job_connection
    holder = jobrun.Holder("maple", "worker", "first")
    waiting, running, ended = [
        jobrun.put(conn, "example", "worker", "writer")[0] for _ in range(3)
    ]
    for number in (waiting, running):
        assert jobrun.take(conn, number, holder, timedelta(minutes=5))
    assert jobrun.wait(conn, waiting, holder, "waiting_time")
    assert jobrun.close(conn, ended, "succeeded")
    assert jobrun.prio(conn, [waiting, running, ended], 1) == 2
    assert jobrun.prio(conn, [ended], 2) == 0
    for number, expected in ((waiting, 1), (running, 1), (ended, 5)):
        run = jobrun.get(conn, number)
        assert run is not None and run.prio == expected
