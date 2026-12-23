"""A reclaim pass must not wait on an earlier slot key while it holds a later one.

One pass reclaims up to two dead runs in id order inside one transaction. The
first keeps the CPU and memory rows it refunded and reserved again. The refund
of the second then reaches a key that sorts before them, on the same host or on
an earlier host. Ascending keys may wait. An earlier busy key must defer the
candidate to the next pass with its debit, owner and holds intact. ``peer1``
holds only that earlier row and never asks for another, so no deadlock can form.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from threading import Event
from time import monotonic

import pytest

from precis import jobrun
from precis.store import _resource_slots_ops as ops
from precis.workers import claim_holds
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as unified
from tests.test_claim_pass_lock_order import ACCT, SIM, _pass
from tests.test_claim_refund_order import _ROW, _held
from tests.test_unified_worker_admission import CAP, HOST, _check, _queue

job_store_connection = unified.job_store_connection
node = unified.node

OTHER = "cedar"  # sorts before the worker's host
LATER = sorted(SIM.requirements())  # rows the first candidate keeps locked
# Stale host, footprint and the position of the busy key in lock_order.
CASES = {
    "same_host": (HOST, ACCT, 0),  # the account sorts before CPU and memory
    "earlier_host": (OTHER, unified.SMALL, -1),  # only the host makes it earlier
}


def _stale(conn, fp, host, owner):
    """A dead claim as its take left it. Debit and expired holds sit on ``host``."""
    number, units = _queue(conn, "simulation", asdict(fp)), fp.requirements()
    assert ops.reserve_resource_slots(conn, host, dict(units))
    reserved = {"host": host, "slots": units}
    reserved = claim_holds.attach(conn, number, reserved, owner, claim.LEASE)
    assert jobrun.take(conn, number, owner, claim.LEASE, reserved=reserved)
    unified.fixtures.seed_run_fields(conn, number, lease_until=claim.PAST)
    lost = conn.execute(unified._EXPIRE, (reserved["hold_ids"], list(units)))
    assert dict(lost.fetchall()) == units
    return number


def _state(conn, number):
    """The run, each hold it owns on any host and every free counter."""
    holds = conn.execute(
        "SELECT id, host, resource, units, expires_at FROM resource_slot_holds "
        "WHERE holder = %s ORDER BY id",
        (f"claim:{number}",),
    ).fetchall()
    free = conn.execute(
        "SELECT host, resource, free FROM resource_slots ORDER BY host, resource"
    ).fetchall()
    return claim._get(conn, number), holds, free


def _parked(watch, done, pid, limit_s=10.0):
    """Blocking pids once the pass waits on a lock, or none once it has returned."""
    deadline = monotonic() + limit_s
    while not done.wait(0.05):  # bounded tick on the pass's completion event
        row = watch.execute("SELECT pg_blocking_pids(%s::int)", (pid,)).fetchone()
        if row[0]:
            return row[0]
        assert monotonic() < deadline, "the pass neither returned nor waited"
    return []


@pytest.mark.parametrize("case", list(CASES))
def test_second_stale_refund_defers_on_an_earlier_busy_key(node, store, case):
    """A reclaim defers a busy earlier key and retakes the dead run on the next pass."""
    host, fp, at = CASES[case]
    c, holder = node
    busy = ops.lock_order(fp.requirements())[at][0]
    assert (host, busy) < (HOST, LATER[0]) and (at == 0 or busy > LATER[-1])
    if host != HOST:
        store.sync_host_resource_slots(host, dict(CAP))
    owner = holder if host == HOST else jobrun.Holder(host, "node", "earlier-boot")
    first = _stale(c, SIM, HOST, holder)
    second = _stale(c, fp, host, owner)
    c.commit()
    old, kept = claim._get(c, first), _state(c, second)
    assert first < second and {row[1] for row in kept[1]} == {host}
    c.commit()
    grants: dict[int, jobrun.Claim] = {}
    done = Event()
    with (
        store.pool.connection() as peer1,
        store.pool.connection() as watch,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        pids = [x.info.backend_pid for x in (c, peer1, watch)]
        assert len(set(pids)) == 3
        # Stand-in for an ascending writer that has taken the earlier row.
        assert peer1.execute(_ROW, (host, busy)).fetchone() == (1,)
        c.execute("SET LOCAL lock_timeout = '10s'")  # bounds a stuck pass
        waiter = pool.submit(_pass, c, 2, grants)
        waiter.add_done_callback(lambda _: done.set())
        try:
            blockers = _parked(watch, done, pids[0])
            held = [r for r in LATER if _held(watch, r)]  # the pass is uncommitted
            why = f"refund of run {second} waited on {host}/{busy} holding {held}"
            assert not blockers, why
            # The first candidate progressed while the earlier key stayed busy.
            assert waiter.result(timeout=15) == [first] and held == LATER
            c.commit()
            assert _state(c, second) == kept  # expired debit, owner, holds untouched
            c.commit()
        finally:
            peer1.rollback()  # free the earlier key whatever the verdict
    now = claim._get(c, first)
    assert (now.state, now.claimed_by) == ("running", holder)
    assert now.reclaims == old.reclaims + 1
    assert _pass(c, 2, grants) == [
        second
    ]  # the next pass reclaims it once the key is free
    c.commit()
    _check(c, holder, (first, SIM), (second, fp))  # one debit, one hold set each
    _, holds, free = _state(c, second)
    assert {row[1] for row in holds} == {HOST}  # no hold stays on the earlier host
    assert all(n == CAP[r] for h, r, n in free if h == OTHER)  # its units are back
    for number in (first, second):
        grant = grants[number]
        assert unified.state_runs.finish(c, number, grant, "succeeded") is not None
    _check(c, holder)
