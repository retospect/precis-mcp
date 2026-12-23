"""Job filters combine run fields with text and tags of the backing record."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from precis import jobrun
from precis.errors import BadInput
from precis.handlers.job import JobHandler
from tests import test_job_swap_5 as app

job_store_connection = app.job_store_connection
job_run_enabled = app.job_run_enabled
request_identity = app.request_identity
jobs = app.jobs
parent = app.parent
pytestmark = app.pytestmark


def test_job_type_and_state_narrow_text_and_tags(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    first = app._put(jobs, parent, text="Juniper", tags=["project:sample"])
    second = app._put(jobs, parent, text="Juniper", tags=["project:sample"])
    third = app._put(jobs, parent, text="Birch")
    assert jobrun.close(conn, first, "failed")
    other, _ = jobrun.put(
        conn,
        "neighbor",
        "ssh_node",
        app.ACTOR,
        parent=parent,
        text="Juniper",
        thing=True,
    )
    conn.commit()
    for args in ({"q": "Juniper"}, {"tags": ["project:sample"]}):
        body = jobs.search(job_type=app.WORK, status="queued", since="24h", **args).body
        assert f"jo{second} " in body
        for wrong in (first, third, other):
            assert f"jo{wrong} " not in body
    failed = jobs.search(job_type=app.WORK, tags=["STATUS:failed"]).body
    assert f"jo{first} " in failed and f"jo{second} " not in failed


def test_order_and_inclusive_bounds(jobs: JobHandler, parent: int) -> None:
    first, middle, last = (app._put(jobs, parent) for _ in range(3))
    rows = jobs.search(job_type=app.WORK).body
    assert (
        rows.index(f"jo{last} ")
        < rows.index(f"jo{middle} ")
        < rows.index(f"jo{first} ")
    )
    for body in (
        jobs.search(job_type=app.WORK, id_min=middle, id_max=middle).body,
        jobs.search(job_type=app.WORK, page=2, page_size=1).body,
    ):
        assert (
            f"jo{middle} " in body
            and f"jo{first} " not in body
            and f"jo{last} " not in body
        )


@pytest.mark.parametrize(
    "args",
    [{"since": "later"}, {"until": "soon"}, {"status": "nonsense"}, {"id_min": "td1"}],
)
def test_bad_filters_fail_before_listing(
    jobs: JobHandler, args: dict[str, Any]
) -> None:
    with pytest.raises(BadInput):
        jobs.search(**args)
