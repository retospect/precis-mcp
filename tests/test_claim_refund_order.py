"""Grouped hold refunds lock ``resource_slots`` rows in ``lock_order``.

A claim reserves one slot row per statement in ``lock_order``. A refund that
locks the same rows in another order can deadlock with it. Each trial parks
the refund behind one locked row. A third backend then probes the other rows
with NOWAIT. Rows earlier in ``lock_order`` must be held and later rows free.
"""

from concurrent.futures import ThreadPoolExecutor
from functools import partial

import psycopg
import pytest

from precis.store import _resource_slots_ops as ops
from precis.workers import claim_holds
from tests import test_claim_hold_transfer as transfer
from tests.test_unified_worker_admission import (
    _EXPIRE,
    HOST,
    _await_slot_wait,
    _owed,
)

job_store_connection = transfer.job_store_connection
node = transfer.node

_ROW = "SELECT 1 FROM resource_slots WHERE host = %s AND resource = %s FOR UPDATE"
# This pair sorts one way by code point and the other way in most locales.
EXTRA = {"llm:order_b": 1, "llm_order_a": 1}
EXIT = {"cpu_milli": 500, "mem_mb": 512, **EXTRA}


def _expired_coding_run(node, store):
    """Sweep arm. One fake coding run whose every hold has expired."""
    conn, _ = node
    run = transfer._start(node, "coding")
    units = run.reserved["slots"]
    lost = conn.execute(_EXPIRE, (run.reserved["hold_ids"], list(units))).fetchall()
    assert dict(lost) == units
    conn.commit()
    # Storage alone cannot authorize refunding a claim. Exercise the
    # heartbeat's locked owner check for every ordering trial below.
    assert ops.reclaim_expired_slot_holds(conn) == 0
    conn.commit()
    return units, partial(
        ops.reclaim_expired_slot_holds, can_refund=claim_holds.can_refund_expired
    )


def _worker_owned_holds(node, store):
    """Exit arm. Debited holds outside any claim, stamped with the worker's boot."""
    conn, holder = node
    owner = f"{HOST}:4242"
    store.sync_host_resource_slots(HOST, dict(EXTRA))
    assert ops.reserve_resource_slots(conn, HOST, dict(EXIT))
    for resource, units in ops.lock_order(EXIT):
        ops.insert_slot_hold(
            conn,
            HOST,
            resource,
            units,
            owner,
            600.0,
            holder_identity=(holder.boot, holder.process, holder.host),
        )
    conn.commit()
    return EXIT, lambda peer: ops.delete_slot_holds_for_holder(peer, owner, holder.boot)


def _job_holds(node, store, arm):
    """Cover both named and bare admission holds that accompany a real worker."""
    conn, _ = node
    owner = "job:723:4444:600" if arm == "child" else "job:723"
    store.sync_host_resource_slots(HOST, dict(EXTRA))
    assert ops.reserve_resource_slots(conn, HOST, dict(EXIT))
    ids = [
        ops.insert_slot_hold(conn, HOST, resource, units, owner, 600.0)
        for resource, units in ops.lock_order(EXIT)
    ]
    conn.commit()
    if arm == "child":
        return EXIT, lambda peer: ops.delete_job_child_slot_holds(peer, HOST, ids)
    if arm == "bare":
        return EXIT, lambda peer: ops.delete_bare_job_slot_holds(peer, ids)
    return EXIT, lambda peer: ops.delete_job_slot_holds(peer, 723)


def _held(watch, resource):
    """True when another transaction holds this slot row. The probe never waits."""
    try:
        assert watch.execute(_ROW + " NOWAIT", (HOST, resource)).fetchone() == (1,)
        return False
    except psycopg.errors.LockNotAvailable:
        return True
    finally:
        watch.rollback()


@pytest.mark.parametrize("arm", ["sweep", "exit", "child", "bare", "job"])
def test_grouped_refund_locks_slot_rows_in_lock_order(node, store, arm):
    """A refund takes slot locks in order and returns each unit once."""
    c, _ = node
    if arm == "sweep":
        units, refund = _expired_coding_run(node, store)
    elif arm == "exit":
        units, refund = _worker_owned_holds(node, store)
    else:
        units, refund = _job_holds(node, store, arm)
    order = [resource for resource, _ in ops.lock_order(units)]
    assert len(order) >= 3
    # Best effort. Rewrite the rows last to first so heap order opposes lock order.
    for resource in reversed(order):
        ops.release_resource_slots(c, HOST, {resource: 0})
        c.commit()
    _owed(c, units)
    c.commit()
    with (
        store.pool.connection() as peer,
        store.pool.connection() as watch,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        pid = peer.info.backend_pid
        assert len({c.info.backend_pid, pid, watch.info.backend_pid}) == 3
        for at, blocked in enumerate(order):
            assert c.execute(_ROW, (HOST, blocked)).fetchone() == (1,)
            peer.execute("SET LOCAL lock_timeout = '10s'")  # bounds a stuck refund
            waiter = pool.submit(refund, peer)
            try:
                blockers, tables = _await_slot_wait(watch, waiter, pid)
                assert blockers == [c.info.backend_pid]
                assert tables == ["resource_slots"]
                held = [r for r in order if r != blocked and _held(watch, r)]
            finally:
                c.rollback()  # free the blocked row whatever the verdict
            assert waiter.result(timeout=15) == len(order)
            peer.rollback()  # undo the trial so every row starts from the same state
            assert held == order[:at], f"waited on {blocked} while holding {held}"
    _owed(c, units)  # no trial left a refund behind
    assert refund(c) == len(order)
    c.commit()
    assert c.execute(
        "SELECT count(*) FROM resource_slots WHERE host=%s AND free<>capacity",
        (HOST,),
    ).fetchone() == (0,)
    _owed(c)  # one committed pass returns every unit
    assert refund(c) == 0
    c.commit()
    _owed(c)  # a second pass has nothing left to refund
