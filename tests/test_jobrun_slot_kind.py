"""An advisory gauge is neither a source nor a destination for slot units."""

import pytest

from precis_jobrun import slots


@pytest.fixture
def counters(store):
    with store.pool.connection() as conn, conn.transaction(force_rollback=True):
        yield conn


HOST = "synthetic_gauge"
REFUND = (
    "WITH doomed AS (DELETE FROM resource_slot_holds WHERE id=%s "
    "RETURNING host,resource,units" + slots.REFUND_DELETED
)


def _observe(c):
    return dict(
        c.execute(
            "SELECT resource,free FROM resource_slots WHERE host=%s", (HOST,)
        ).fetchall()
    )


def _seed(c):
    c.execute(
        "INSERT INTO resource_slots(host,resource,capacity,free,kind) VALUES "
        "(%s,'cpu_milli',2,2,'hard'),(%s,'mem',4,3,'soft')",
        (HOST, HOST),
    )


@pytest.mark.parametrize("operation", ["prepare", "reserve", "credit"])
def test_a_soft_reading_never_receives_or_supplies_a_counted_unit(counters, operation):
    """Soft measurements cannot fund a request or interfere with hard CPU accounting."""
    c = counters
    _seed(c)
    units = {"mem": 1, "cpu_milli": 1}
    want = {"mem": 3, "cpu_milli": 2}
    locks = slots.SlotLocks(c)
    if operation == "prepare":
        assert not locks.prepare(HOST, units, debit=True)
    elif operation == "reserve":
        assert not slots.reserve_resource_slots(c, HOST, units)
    else:
        slots.release_resource_slots(c, HOST, {"mem": 1})
    assert _observe(c) == want
    assert locks.prepare(HOST, {"cpu_milli": 1}, debit=True)
    assert slots.reserve_resource_slots(c, HOST, {"cpu_milli": 1})
    assert _observe(c) == {**want, "cpu_milli": 1}
    slots.release_resource_slots(c, HOST, {"cpu_milli": 1})
    assert _observe(c) == want


@pytest.mark.parametrize("path", ["direct", "grouped"])
@pytest.mark.parametrize("changed", [False, True])
def test_late_credit_never_rewrites_a_different_kind_of_row(counters, path, changed):
    """A late credit leaves a soft balance at zero and restores a hard unit."""
    c = counters
    _seed(c)
    units = {"cpu_milli": 1}
    assert slots.reserve_resource_slots(c, HOST, units)
    if path == "grouped":
        key = slots.insert_hold(
            c,
            slots.HoldRequest(
                host=HOST,
                resource="cpu_milli",
                units=1,
                holder="synthetic",
                ttl_s=180,
                holder_host=None,
                process=None,
                boot=None,
            ),
        )
    if changed:
        c.execute(
            "UPDATE resource_slots SET kind='soft',free=0 WHERE host=%s AND resource='cpu_milli'",
            (HOST,),
        )
    if path == "grouped":
        assert c.execute(REFUND, (key,)).fetchone() == (1, 0 if changed else 1)
        assert c.execute(REFUND, (key,)).fetchone() == (0, 0)
    else:
        slots.release_resource_slots(c, HOST, units)
    assert _observe(c) == {"cpu_milli": 0 if changed else 2, "mem": 3}
