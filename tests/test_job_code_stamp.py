"""Report the last execution host and build on an unrestricted job card."""

from __future__ import annotations

import re
from dataclasses import asdict
from datetime import timedelta

import pytest

from precis import jobrun
from precis.content import gate
from precis.dispatch import Hub
from precis.handlers.job import JobHandler
from precis.handlers.skill import code_stamp
from tests import test_unified_worker_admission as cases

job_store_connection = cases.job_store_connection
node = cases.node


def test_code_stamp_is_version_at_sha_and_cached() -> None:
    stamp = code_stamp()
    assert re.match(r"^[^@\s]+@[^@\s]+$", stamp), stamp
    assert code_stamp() is stamp


@pytest.mark.db
def test_job_view_renders_ran_on_from_lease_meta(node, hub: Hub) -> None:
    conn, holder = node
    number = cases._queue(conn, "coding", asdict(cases.CODE))
    job = JobHandler(hub=hub)
    conn.commit()
    assert "ran_on:" not in job.get(id=number).body
    grant = cases._one(conn, "coding", number)
    cases._end(conn, number, grant)
    conn.commit()
    body = job.get(id=number).body
    assert f"ran_on: {holder.host} (code {code_stamp()})" in body
    with gate.credential(lambda kind, id: True):
        narrow = job.get(id=number).body
    assert "succeeded" in narrow
    assert "ran_on:" not in narrow and code_stamp() not in narrow


@pytest.mark.db
def test_job_view_flags_an_unstamped_pre_fix_row(node, hub: Hub) -> None:
    conn, holder = node
    number = cases._queue(conn, "coding", asdict(cases.CODE))
    assert jobrun.take(conn, number, holder, timedelta(minutes=5), code=None)
    conn.commit()
    body = JobHandler(hub=hub).get(id=number).body
    assert f"ran_on: {holder.host} (code unstamped)" in body
