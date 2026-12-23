"""A take refused by an owner hold must return its retained reservation once."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from mcp_dispatch_pg import Holder

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers.claim_order import Policy
from precis.workers.claim_runs import Admission, Limits, claim_runs

job_database = fixtures.job_database
job_connection = fixtures.job_connection
NOW = datetime(2020, 1, 1, tzinfo=UTC)
PAST = datetime(2000, 1, 1, tzinfo=UTC)
HOLDER = Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)
RESERVED = {"host": "maple", "slots": {"gpu": 1}}
POLICY = Policy(
    class_rank=True,
    age_step_s=0,
    class_age_s=3600,
    factory_types=frozenset(),
    release_types=frozenset(),
    lane_weights={},
    eligible_lanes=frozenset(),
    host_count={},
    warm_model={},
    default_host="maple",
    background_every=100,
    charge_s=1,
    requires=lambda run: {},
    model=lambda run: None,
)


def _put(connection: psycopg.Connection[Any], **values: Any) -> int:
    number, created = jobrun.put(
        connection, "alpha", "lane", "writer", due_at=PAST, **values
    )
    assert created
    fixtures.seed_run_fields(connection, number, queued_at=NOW)
    return number


@pytest.mark.parametrize("reclaimed", [False, True])
def test_owner_hold_between_admit_and_take_refunds_the_reservation_once(
    job_connection: psycopg.Connection[Any], reclaimed: bool
) -> None:
    """An owner hold set after admission refunds that reservation once and the next run is taken."""
    refused = _put(job_connection, thing=True, title="held owner")
    if reclaimed:  # a dead claim with no open handle, which a hold still blocks
        assert jobrun.take(job_connection, refused, HOLDER, LEASE)
        fixtures.seed_run_fields(job_connection, refused, lease_until=PAST)
    accepted = _put(job_connection)
    free = {"gpu": 2}  # the shared host budget
    admitted: list[tuple[int, bool]] = []
    refunds: list[tuple[int, Any]] = []

    def admit(run: jobrun.Run, is_reclaim: bool) -> Admission:
        admitted.append((run.id, is_reclaim))
        free["gpu"] -= 1  # admission retains one slot before the take
        if run.id == refused:
            # Same transaction, after candidates or lock and before job.take.
            assert run.record is not None
            held = job_connection.execute(
                "SELECT job.hold(%s::bigint[], %s, %s)",
                ([run.record], "pilot hold", "writer"),
            ).fetchone()
            assert held == (1,)
        return Admission(reserved=RESERVED)

    def refund(run: jobrun.Run, value: Any) -> None:
        refunds.append((run.id, value))
        free["gpu"] += value["slots"]["gpu"]

    result = claim_runs(
        job_connection,
        executor="lane",
        host="maple",
        target="maple",
        holder=HOLDER,
        lease=LEASE,
        code="example",
        limit=1,
        now=NOW,
        policy=POLICY,
        usage={},
        ticks=0,
        limits=Limits({}, None, {}),
        types={"alpha"},
        paused=lambda runs: (),
        admit=admit,
        refund=refund,
        serialize=lambda name: True,
    )

    # Reproduction checks. Only the hold refused the take and the pass moved on.
    assert admitted == [(refused, reclaimed), (accepted, False)]
    assert [run.id for run in result.runs] == [accepted]
    stored = jobrun.get(job_connection, refused)
    kept = jobrun.get(job_connection, accepted)
    assert stored is not None and kept is not None
    assert stored.state == ("running" if reclaimed else "queued")
    assert stored.reclaims == 0 and stored.reserved is None
    assert kept.state == "running" and kept.reserved == RESERVED
    assert jobrun.lock(job_connection, [refused], "lane", "maple", 1) == []
    job_connection.execute("SELECT job.release(%s::bigint[])", ([stored.record],))
    locked = jobrun.lock(job_connection, [refused], "lane", "maple", 1)
    assert [run.id for run in locked] == [refused]
    # Contract under test. The refused admission's reservation comes back once.
    assert refunds == [(refused, RESERVED)]
    assert free == {"gpu": 1}
