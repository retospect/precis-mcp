"""Capacity retraction must not free a live hold."""

import pytest

from precis.workers import admission

RES = "llm:pilot-slot"  # llm: prefix so the catalog reconcile owns it too
ONE = admission.Footprint(llm={RES: 1})


def _tx(store, fn):
    with store.pool.connection() as conn, conn.transaction():
        return fn(conn)


def _admit(store, host, holder):
    return _tx(store, lambda c: admission.admit(c, host, ONE, holder, ttl_s=3600.0))


def _release(store, adm) -> int:
    return _tx(store, lambda c: admission.release(c, adm))


def _state(store, host) -> tuple[int, int, int]:  # capacity, free, live held units
    (slot,) = store.resource_slots_for_host(host)
    sql = "SELECT COALESCE(SUM(units), 0) FROM resource_slot_holds WHERE host = %s"
    held = _tx(store, lambda c: c.execute(sql, (host,)).fetchall()[0][0])
    return slot.capacity, slot.free, int(held)


def _publish(store, via, host, cap) -> None:  # cap 0 withdraws the slot
    if via == "probe":  # zero deletes the row
        store.sync_host_resource_slots(host, {RES: cap})
    elif via == "capacity":  # zero deletes the row
        store.sync_host_capacity(host, {RES: cap})
    else:  # catalog reconcile, where an absent key deletes the row
        rows = [s for s in store.all_resource_slots() if s.resource.startswith("llm:")]
        want = {(s.host, s.resource): s.capacity for s in rows if s.host != host}
        store.reconcile_llm_served_slots({**want, (host, RES): cap} if cap else want)


@pytest.mark.parametrize("via", ["probe", "capacity", "catalog"])
def test_readvertised_slot_stays_held_by_the_first_job(store, via) -> None:
    """A withdrawn then readvertised slot admits no second job until the first hold is released."""
    host = f"ret-{via}"
    _publish(store, via, host, 1)
    first = _admit(store, host, "coding")
    assert first is not None and _admit(store, host, "sim") is None
    _publish(store, via, host, 0)  # withdrawn while the first job still holds
    assert _admit(store, host, "sim") is None
    _publish(store, via, host, 1)  # advertised again under the live hold
    assert _admit(store, host, "sim") is None, "double reservation"
    assert _release(store, first) == 1 and _state(store, host) == (1, 1, 0)
    second = _admit(store, host, "sim")
    assert second is not None and _release(store, first) == 0  # idempotent
    assert _state(store, host) == (1, 0, 1) and _admit(store, host, "late") is None


def test_withdrawn_slot_with_a_live_hold_reads_full(store) -> None:
    """Launch fit fails on a slot withdrawn while an admitted hold is still live."""
    _publish(store, "probe", "ret-window", 1)
    assert _admit(store, "ret-window", "coding") is not None
    _publish(store, "probe", "ret-window", 0)
    assert not _tx(store, lambda c: admission.launch_fits(c, "ret-window", ONE))


@pytest.mark.parametrize("via", ["probe", "capacity", "catalog"])
def test_grow_and_shrink_controls_keep_live_holds(store, via) -> None:
    """Growing a held slot admits one more job and shrinking it admits none until both holds end."""
    host = f"ctl-{via}"
    _publish(store, via, host, 1)
    first = _admit(store, host, "coding")
    _publish(store, via, host, 2)  # grow under one hold adds exactly one unit
    second = _admit(store, host, "sim")
    assert first and second and _state(store, host) == (2, 0, 2)
    _publish(store, via, host, 1)  # shrink under two holds, full until both leave
    assert _admit(store, host, "late") is None
    assert _release(store, first) == 1 and _admit(store, host, "late") is None
    assert _release(store, first) == 0 and _release(store, second) == 1
    assert _state(store, host) == (1, 1, 0) and _admit(store, host, "late") is not None


@pytest.mark.parametrize("release_first", [True, False])
def test_unadvertised_bare_debit_cannot_be_forgotten(store, release_first):
    """Reservations from an older claim may still be charged without TTL rows."""
    from precis.store import _resource_slots_ops as slots
    from precis.workers.executors import _common
    from tests.test_claim_gates import _advertise

    host = "existing-debit"
    demand = {RES: 1}
    with store.pool.connection() as conn, conn.transaction():
        _advertise(conn, demand, host=host)
        assert slots.reserve_resource_slots(conn, host, demand)
    _publish(store, "probe", host, 0)
    assert store.resource_slots_for_host(host) == []
    assert all(slot.host != host for slot in store.all_resource_slots())
    assert host not in _tx(store, _common._advertised_by_host)
    assert not _tx(store, lambda c: admission.launch_fits(c, host, ONE))
    if release_first:
        _tx(store, lambda c: slots.release_resource_slots(c, host, demand))
    _publish(store, "capacity", host, 1)
    if not release_first:
        assert _admit(store, host, "competitor") is None
        _tx(store, lambda c: slots.release_resource_slots(c, host, demand))
    assert _state(store, host) == (1, 1, 0)
    assert _admit(store, host, "competitor") is not None
