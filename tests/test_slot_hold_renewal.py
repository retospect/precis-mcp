"""Expired slot holds cannot be renewed, even before a sweep.

Real store fixture, SQL and store APIs only. No OS process and no sleep. Each wait is a
bounded poll of one database condition. A bystander hold keeps free under capacity so the
cap cannot hide a double refund. The sweep is fleet-wide, so assertions are host-scoped."""

import threading
import time

from precis.store import _resource_slots_ops as ops
from precis.workers import admission
from precis.workers.admission import Footprint

HELD = {"cpu_milli": 3, "mem_mb": 3}  # capacity 8, bystander 2, pilot 3
FREED = {"cpu_milli": 6, "mem_mb": 6}  # the pilot's units refunded exactly once
_SET = "UPDATE resource_slot_holds SET expires_at = "
_EXPIRE = _SET + "now() - interval '1 second' WHERE id = ANY(%s) RETURNING id"
_SOON = (
    _SET + "clock_timestamp() + interval '1 second' WHERE id = %s RETURNING expires_at"
)
_MIDWAY = (
    _SET + "%s::timestamptz + (clock_timestamp() - %s::timestamptz) / 2 WHERE id = %s"
)
_LIVE = "SELECT expires_at > clock_timestamp() FROM resource_slot_holds WHERE id = %s"
_BLOCKED = (
    "SELECT xact_start FROM pg_stat_activity WHERE %s::int = ANY(pg_blocking_pids(pid))"
)


def _seed(store, host):
    store.sync_host_resource_slots(host, {"cpu_milli": 8, "mem_mb": 8})
    with store.pool.connection() as c, c.transaction():
        assert admission.admit(c, host, Footprint(cpu_milli=2, mem_mb=2), "t:bystander")
        adm = admission.admit(
            c, host, Footprint(cpu_milli=3, mem_mb=3), "t:pilot", ttl_s=600.0
        )
    assert adm is not None
    return adm, [
        h.hold_id for h in adm.holds
    ]  # ids in lock order, cpu_milli then mem_mb


def _free(store, host):
    return {s.resource: s.free for s in store.resource_slots_for_host(host)}


def _tx(store, fn):
    with store.pool.connection() as c, c.transaction():
        return fn(c)


def _sql(store, sql, *params):
    row = _tx(store, lambda c: c.execute(sql, params).fetchone())
    return row and row[0]


def _renew(store, ids):
    return _tx(store, lambda c: ops.renew_slot_holds(c, ids, 600.0))


def _until(store, sql, param, timeout_s=20.0):
    """Poll one SQL condition, a round trip per pass. Returns its first truthy value."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if value := _sql(store, sql, param):
            return value
        time.sleep(0.01)
    raise AssertionError(f"never true: {sql}")


def _in_thread(store, fn):
    """Run fn(conn) in its own transaction on a thread. The box receives its result."""
    box = []
    thread = threading.Thread(target=lambda: box.append(_tx(store, fn)))
    thread.start()
    return thread, box


def test_renewal_after_deadline_before_sweep_is_refused(store):
    """Renewing expired, unswept holds returns 0 and refunds nothing until the sweep frees the units."""
    _adm, ids = _seed(store, "rn1")
    _sql(store, _EXPIRE, ids)
    assert _renew(store, ids) == 0  # expired and not yet swept, so no late renewal
    assert [_sql(store, _LIVE, i) for i in ids] == [
        False,
        False,
    ]  # deadlines did not move
    assert _free(store, "rn1") == HELD  # a refused renewal refunds nothing itself
    store.reclaim_expired_slot_holds()
    assert _free(store, "rn1") == FREED


def test_renewal_that_waits_on_a_lock_past_the_deadline_is_refused(store):
    """A renewal whose hold expires during its lock wait returns 0 and the sweep refunds that hold."""
    _adm, (cpu, _mem) = _seed(store, "rn2")
    with store.pool.connection() as a, a.transaction():
        a.execute("SELECT 1 FROM resource_slot_holds WHERE id = %s FOR UPDATE", (cpu,))
        thread, out = _in_thread(store, lambda c: ops.renew_slot_holds(c, [cpu], 600.0))
        began = _until(
            store, _BLOCKED, a.info.backend_pid
        )  # the waiter's transaction start
        a.execute(
            _MIDWAY, (began, began, cpu)
        )  # the deadline falls inside the lock wait
    thread.join(30)
    assert out == [0], (
        out
    )  # in time when its transaction began, late when the lock arrived
    store.reclaim_expired_slot_holds()
    assert _free(store, "rn2") == {
        "cpu_milli": 6,
        "mem_mb": 3,
    }  # swept once, never revived


def test_valid_renewal_wins_its_race_with_the_sweep(store):
    """A sweep waits for a timely renewal and leaves the renewed hold intact."""
    _adm, (cpu, _mem) = _seed(store, "rn3")
    with store.pool.connection() as r, r.transaction():
        deadline = _sql(store, _SOON, cpu)  # committed with one second of validity left
        assert ops.renew_slot_holds(r, [cpu], 600.0) == 1, (
            "refused in time, or staging overran"
        )
        _until(
            store, "SELECT clock_timestamp() > %s::timestamptz", deadline
        )  # deadline passed
        thread, out = _in_thread(store, ops.reclaim_expired_slot_holds)
        _until(
            store, _BLOCKED, r.info.backend_pid
        )  # the sweep queues behind the renewal
    thread.join(30)
    assert len(out) == 1, out  # the sweep finished without error
    assert _sql(store, _LIVE, cpu) is True  # the committed renewal wins
    assert _free(store, "rn3") == HELD  # and nothing was refunded


def test_repeated_cleanup_refunds_exactly_once(store):
    """Two rounds of sweep, release, holder cleanup and renewal refund expired units exactly once."""
    adm, ids = _seed(store, "rn4")
    _sql(store, _EXPIRE, ids)
    for _ in range(2):  # sweep, release, holder cleanup and renewal, each of them twice
        store.reclaim_expired_slot_holds()
        assert _tx(store, lambda c: admission.release(c, adm)) == 0
        assert (
            _tx(store, lambda c: ops.delete_slot_holds_for_holder(c, "t:pilot", None))
            == 0
        )
        assert _renew(store, ids) == 0
        assert _free(store, "rn4") == FREED


def test_partial_disappearance_renews_only_live_holds_and_refunds_once(store):
    """Renewal extends only the live hold and each unit returns exactly once."""
    adm, (cpu, mem) = _seed(store, "rn5")
    _sql(store, _EXPIRE, [cpu])
    assert _renew(store, [cpu, mem]) == 1  # the expired half is not revived
    assert (_sql(store, _LIVE, cpu), _sql(store, _LIVE, mem)) == (False, True)
    store.reclaim_expired_slot_holds()
    assert _free(store, "rn5") == {"cpu_milli": 6, "mem_mb": 3}
    assert (
        _renew(store, [cpu, mem]) == 1
    )  # the swept half is gone and the count says so
    assert [_tx(store, lambda c: admission.release(c, adm)) for _ in range(2)] == [1, 0]
    assert _free(store, "rn5") == FREED
