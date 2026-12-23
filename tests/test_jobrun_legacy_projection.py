"""Exercise hold-aware restart counts and each legacy read with no native schema."""

import re
from datetime import UTC, datetime
from typing import Any, Literal

import psycopg
import pytest

from precis import jobrun
from precis.jobrows import names
from precis.jobrun import owner_hold
from precis.store.migrate import packaged_migrator
from tests.test_jobrun_conformance import _Pair
from tests.test_jobrun_conformance import job_database as job_database
from tests.test_jobrun_conformance import pair as pair
from tests.test_port_copy import copy_database as copy_database

pytestmark = pytest.mark.db


class _Legacy:
    """Check the rendered statement, then execute it against the refs store."""

    def __init__(self, conn: Any):
        self.conn = conn
        self.statements = 0

    def execute(self, query: str, *args: Any) -> Any:
        assert not re.search(
            r"\b(?:(?:core|job)\s*\.|claimed_by\b)", query, re.IGNORECASE
        ), query
        self.statements += 1
        return self.conn.execute(query, *args)


@pytest.mark.parametrize("lease", ["live", "dead"])
def test_all_legacy_reads_work_without_a_job_schema(
    copy_database: str, lease: Literal["live", "dead"]
) -> None:
    # Earlier job_store_connection tests can install job on the shared clone.
    # Provision this separate, empty database with the original refs layout.
    """Eight legacy queries return no runs without referencing either native schema."""
    packaged_migrator(copy_database, use_baseline=False).apply_all()
    with psycopg.connect(copy_database) as conn:
        assert conn.execute("SELECT to_regnamespace('job')").fetchone() == (None,)
        legacy: Any = _Legacy(conn)
        where = jobrun.Where(
            ids=[711],
            parent=[710],
            record=[712],
            job_type=["arithmetic"],
            executor="lane",
            target_host="maple",
            for_host="maple",
            states=["running"],
            idem_key="a0",
            idem_prefix="a",
            origin="background",
            share_key="a",
            holder_host=["maple"],
            holder_process="worker",
            lease=lease,
            handle_open=False,
            reserved_host="maple",
            wake_kind="alert",
            params={"n": 1},
            data={"item": "x"},
            time="queued_at",
            since=datetime(2000, 1, 1, tzinfo=UTC),
            until=datetime(2099, 1, 1, tzinfo=UTC),
            after=710,
            before=712,
            skip_inactive=[711],
        )
        assert names.get(legacy, -1) is None
        assert names.hold(legacy, -1) is None
        assert names.try_hold(legacy, -1) is None
        assert not names.runs(legacy, where)
        assert not names.pick(legacy, where, limit=1)
        assert not names.count(legacy, where, by=["holder_host", "holder_process"])
        assert names.count(legacy, where)[0].n == 0
        assert not names.history(legacy, [-1])
        assert legacy.statements == 8


def _check(read: Any, conn: Any, where: jobrun.Where, count: int) -> None:
    assert read.count(conn, where)[0].n == count
    assert len(read.runs(conn, where)) == count
    assert len(read.pick(conn, where, limit=2)) == count


@pytest.mark.parametrize("target", ["self", "parent"])
def test_a_held_expired_run_consumes_capacity_until_release(
    pair: _Pair, target: str
) -> None:
    """Native reads count an expired run while an owner hold covers it or its parent."""
    parent = pair.put()
    child = pair.put(parent=parent)
    pair.take(child, seconds=-1)
    old = pair.where(0, skip_inactive=[child], states=["running"])
    new = pair.where(1, skip_inactive=[child], states=["running"])
    _check(names, pair.old, old, 1)
    _check(jobrun, pair.new, new, 0)
    owner = pair.records[1][parent if target == "parent" else child]
    assert owner_hold.hold(pair.new, [owner], "wait", "system") == 1
    _check(jobrun, pair.new, new, 1)
    assert owner_hold.release(pair.new, [owner]) == 1
    _check(jobrun, pair.new, new, 0)
    _check(names, pair.old, old, 1)


@pytest.mark.parametrize("state", ["lease", "handle", "attempt"])
def test_active_or_unresolved_runs_still_consume_capacity(
    pair: _Pair, state: str
) -> None:
    """A run with a live lease, open handle, or pending submit counts in legacy and native reads."""
    logical = pair.put()
    pair.take(logical, seconds=300 if state == "lease" else -1)
    if state == "handle":
        pair.patch(logical, handle_open=True)
    if state == "attempt":
        pair.patch(logical, data={"submit_attempt": "pending"})
    for side, (read, connection) in enumerate(((names, pair.old), (jobrun, pair.new))):
        _check(
            read,
            connection,
            pair.where(side, skip_inactive=[logical], states=["running"]),
            1,
        )
