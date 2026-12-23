"""An overlapping worker dispatch never inherits the next grant for the same run."""

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import timedelta
from time import monotonic

import pytest

from precis import jobrun
from precis.testing import jobrun as fixtures
from tests.test_claim_expiry import HOLDER, LEASE, _claimed, _get, _results
from tests.test_jobrun_claim import PAST

job_database = fixtures.job_database
job_connection = fixtures.job_connection

OPERATIONS = {
    "renew": lambda c, n, h: jobrun.renew(c, n, h, 2 * LEASE),
    "deadline": lambda c, n, h: jobrun.deadline(c, n, PAST, h),
    "handle": lambda c, n, h: jobrun.handle_set(c, n, h, {"pid": 7}),
    "result": lambda c, n, h: jobrun.result(c, n, h, "job_result", "writer"),
    "finish": lambda c, n, h: jobrun.finish(
        c, n, h, "succeeded", footprint={"ru_maxrss_mb": 10}
    ),
    "yield": lambda c, n, h: jobrun.yield_run(c, n, h),
    "wait": lambda c, n, h: jobrun.wait(c, n, h, "waiting_time"),
}


def _cycle(c, before, kind):
    number = before.id
    if kind == "expire":
        fixtures.seed_run_fields(c, number, lease_until=PAST)
    elif kind == "yield":
        assert jobrun.yield_run(c, number, HOLDER)
    else:
        assert jobrun.wait(c, number, HOLDER, "waiting_time")
        assert jobrun.wake(c, number)
    latest = jobrun.take(c, number, HOLDER, LEASE, reserved={"new": True})
    assert latest is not None
    return latest


@pytest.mark.parametrize("kind", ["expire", "yield", "wake", "dead", "new_boot"])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_old_holder_never_changes_a_later_or_invalid_grant(
    job_connection, kind, operation
):
    """Each old-holder operation after expiry, a regrant or a new boot fails and writes nothing."""
    c = job_connection
    first = _claimed(c, LEASE)
    if kind == "dead":
        fixtures.seed_run_fields(c, first.id, lease_until=PAST)
    elif kind == "new_boot":
        jobrun.holder_beat(c, replace(HOLDER, boot="replacement"))
    else:
        _cycle(c, first, kind)
    before = _get(c, first.id)
    value = OPERATIONS[operation](c, first.id, HOLDER)
    assert value is None if operation == "result" else value is False
    assert _get(c, first.id) == before
    assert _results(c) == 0
    assert not c.execute("SELECT n FROM job.footprint").fetchall()


@pytest.mark.parametrize("kind", ["expire", "yield", "wake"])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_only_the_fresh_run_bound_claim_succeeds(job_connection, kind, operation):
    """Stale, peer and future claims fail before generation two writes successfully."""
    c = job_connection
    first = _claimed(c, LEASE)
    peer = _claimed(c, LEASE, "other")
    latest = _cycle(c, first, kind)
    assert first.claim == jobrun.Claim(first.id, HOLDER, 1)
    assert latest.claim == jobrun.Claim(first.id, HOLDER, 2)
    assert latest.reclaims == int(kind == "expire")
    call = OPERATIONS[operation]
    for wrong in (first.claim, peer.claim, replace(latest.claim, generation=3)):
        assert not call(c, first.id, wrong)
    assert not call(c, peer.id, first.claim)
    assert _get(c, first.id) == latest and _get(c, peer.id) == peer
    assert _results(c) == 0
    assert call(c, first.id, latest.claim)


def test_late_renewal_waits_for_the_row_before_checking_time(
    job_database, job_connection
):
    """A renewal blocked on the row lock until the lease lapses returns False and changes nothing."""
    c = job_connection
    first = _claimed(c, LEASE)
    c.execute(
        "UPDATE job.run SET lease_until=clock_timestamp()+interval '1 second' WHERE id=%s",
        (first.id,),
    )
    c.commit()
    with (
        job_database.connect(lock_timeout=5000) as writer,
        ThreadPoolExecutor(1) as pool,
    ):
        locked = jobrun.hold(c, first.id)
        assert locked is not None and locked.lease_until
        try:
            renewal = pool.submit(jobrun.renew, writer, first.id, HOLDER, LEASE)
            until = monotonic() + 4.0
            blocked = False
            while monotonic() < until:
                now, blockers = c.execute(
                    "SELECT clock_timestamp(),pg_blocking_pids(%s)",
                    (writer.info.backend_pid,),
                ).fetchone()
                if now >= locked.lease_until:
                    break
                if c.info.backend_pid in blockers:
                    blocked = True
                assert not wait([renewal], timeout=0.025).done
            assert blocked and now >= locked.lease_until
        finally:
            c.commit()
        assert renewal.result(timeout=3) is False
    assert _get(c, first.id) == locked


@pytest.mark.parametrize("duration", [timedelta(), timedelta(seconds=-1)])
def test_renewal_needs_a_positive_extension(job_connection, duration):
    """A renewal by zero or a negative duration returns False and leaves the live run unchanged."""
    c = job_connection
    live = _claimed(c, LEASE)
    assert jobrun.renew(c, live.id, HOLDER, duration) is False
    assert _get(c, live.id) == live


def test_old_boot_cannot_register_itself_by_taking_another_run(job_connection):
    """A replacement heartbeat fences the old boot from both claims and renewals."""
    c = job_connection
    first = _claimed(c, LEASE)
    new = replace(HOLDER, boot="replacement")
    jobrun.holder_beat(c, new)
    waiting, created = jobrun.put(c, "coding", "lane", "writer")
    assert created
    assert jobrun.take(c, waiting, HOLDER, LEASE) is None
    assert _get(c, waiting).state == "queued"
    assert not jobrun.renew(c, first.id, HOLDER, LEASE)
    assert jobrun.take(c, waiting, new, LEASE)
    assert jobrun.take(c, first.id, new, LEASE)


def test_retired_boot_cannot_recapture_by_a_late_heartbeat(job_connection):
    """A late heartbeat leaves a replaced boot unable to renew, and the new boot takes the run."""
    c = job_connection
    first = _claimed(c, LEASE)
    new = replace(HOLDER, boot="replacement")
    jobrun.holder_beat(c, new)
    jobrun.holder_beat(c, HOLDER)
    assert not jobrun.renew(c, first.id, HOLDER, LEASE)
    assert jobrun.take(c, first.id, new, LEASE)
