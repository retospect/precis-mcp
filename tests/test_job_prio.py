"""Job priority and origin are validated before the native enqueue."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from precis import jobrun
from precis.errors import BadInput, Unsupported
from precis.handlers.job import JobHandler
from precis.store.revision_context import revision_context
from tests import test_job_swap_5 as app

job_store_connection = app.job_store_connection
job_run_enabled = app.job_run_enabled
request_identity = app.request_identity
jobs = app.jobs
parent = app.parent
pytestmark = app.pytestmark


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"prio": 0}, "out of range"),
        ({"prio": 11}, "out of range"),
        ({"prio": "high"}, "must be an int 1..10"),
        ({"origin": "cron"}, "origin must be one of"),
        ({"origin": "human"}, "origin='human'"),
    ],
)
def test_invalid_priority_and_origin_write_nothing(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    arguments: dict[str, Any],
    reason: str,
) -> None:
    with revision_context(actor="agent"), pytest.raises(BadInput, match=reason):
        app._put(jobs, parent, **arguments)
    assert jobrun.runs(job_store_connection, jobrun.Where(parent=parent)) == []


def test_put_stamps_prio_and_origin(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    number = app._put(jobs, parent, prio=8, origin="background")
    before = app._run(job_store_connection, number)
    assert (before.prio, before.origin) == (8, "background")
    with pytest.raises(Unsupported, match="prio"):
        jobs.tag(id=number, prio=2)
    with pytest.raises(Unsupported, match="retry"):
        jobs.put(id=number, mode="retry", prio=3)
    assert app._run(job_store_connection, number) == before
