"""Check both sides of the boot lock against the physical reservation clock."""

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict
from datetime import timedelta
from time import monotonic

import pytest

from precis import jobrun
from precis.workers import claim_holds, state_runs
from precis_jobrun import slots
from precis_worker import holds as physical_holds
from tests import test_unified_worker_admission as cases
from tests.slot_expiry import expire
from tests.test_claim_hold_transfer import _start
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CODE

node = cases.node
job_store_connection = cases.job_store_connection


def _write(peer, run, operation):
    if operation == "current":
        return claim_holds.current(peer, run.id, run.claim)
    if operation == "renew":
        return claim_holds.renew(peer, run.id, run.claim, timedelta(minutes=10))
    return state_runs.finish(peer, run.id, run.claim, "succeeded")


def _block(c, worker, future, expiry):
    blocked = False
    until = monotonic() + 6
    try:
        while monotonic() < until:
            now, waiters = c.execute(
                "SELECT clock_timestamp(),pg_blocking_pids(%s)",
                (worker.info.backend_pid,),
            ).fetchone()
            if now >= expiry:
                break
            blocked |= c.info.backend_pid in waiters
            assert not wait([future], timeout=0.025).done
        assert blocked and now >= expiry
    finally:
        c.commit()


@pytest.mark.parametrize("operation", ["current", "renew", "finish"])
def test_a_hold_expiring_during_the_boot_lock_refuses_all_writes(
    node, store, operation
):
    """A hold expiring during a boot lock wait prevents checks, renewal and settlement."""
    c, holder = node
    run = _start(node, "coding")
    assert run.lease_until
    try:
        with store.pool.connection() as peer, ThreadPoolExecutor(1) as pool:
            peer.execute("SET LOCAL lock_timeout='8s'")
            (expiry,) = c.execute(
                "UPDATE resource_slot_holds SET expires_at=clock_timestamp()+interval '1.5 second' WHERE id=%s RETURNING expires_at",
                (run.reserved["hold_ids"][0],),
            ).fetchone()
            assert expiry < run.lease_until
            c.commit()
            assert c.execute(
                "SELECT 1 FROM core.holder_seen WHERE host=%s AND process=%s AND boot=%s FOR UPDATE",
                (holder.host, holder.process, holder.boot),
            ).fetchone() == (1,)
            future = pool.submit(_write, peer, run, operation)
            _block(c, peer, future, expiry)
            result = future.result(timeout=3)
        assert not result
        assert _get(c, run.id) == run and jobrun.owns(c, run.id, run.claim)
        assert len(cases._holds(c, run.id)) == len(CODE.requirements())
        cases._owed(c, CODE.requirements())
    finally:
        c.rollback()
        state_runs.close(c, run.id, "failed", force=True)
        c.commit()


@pytest.mark.parametrize("expired", [False, True])
def test_first_hold_period_uses_the_granted_lease_or_rolls_back(
    node, monkeypatch, expired
):
    """A take extends holds beyond the lease and rolls back if a new hold expires."""
    c, holder = node
    n = cases._queue(c, "coding", asdict(CODE))
    before = _get(c, n)
    attach = physical_holds.attach
    checked = []

    def narrowed(conn, run, reservation, owner, lease):
        fresh = attach(conn, run, reservation, owner, lease)
        if expired:
            expire(conn, fresh["hold_ids"][0])
        else:
            conn.execute(
                "UPDATE resource_slot_holds SET expires_at=clock_timestamp()+interval '10 seconds' WHERE id=ANY(%s)",
                (fresh["hold_ids"],),
            )
        checked.append(fresh)
        return fresh

    monkeypatch.setattr(physical_holds, "attach", narrowed)
    actual = cases._take(c, "coding")
    assert len(checked) == 1
    if expired:
        assert actual == []
        assert _get(c, n) == before
        assert cases._holds(c, n) == []
        cases._check(c, holder)
    else:
        assert actual == [n]
        deadline = _get(c, n).lease_until
        assert deadline is not None
        assert {row[-1] for row in cases._holds(c, n)} == {
            deadline + timedelta(seconds=slots.TTL_MARGIN_S)
        }
        cases._check(c, holder, (n, CODE))
