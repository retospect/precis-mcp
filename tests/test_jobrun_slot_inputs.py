"""An invalid demand or refund cannot change a different job's balance."""

from dataclasses import replace
from typing import Any, cast

import pytest
from psycopg import Connection

from precis_jobrun import slots


class NoStatements:
    def execute(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("invalid ledger input reached the database")


# This sentinel implements only the method the reject path must never call.
NO_QUERY = cast(Connection[Any], NoStatements())
HOLD = slots.HoldRequest(
    host="maple",
    resource="gpu",
    units=1,
    holder="test",
    ttl_s=1,
    holder_host="maple",
    process="node",
    boot="b",
)

BAD = (True, False, -1, 0.3, 1.0, "1", None, 2**31)


@pytest.mark.parametrize(
    "operation", ["reserve", "release", "prepare", "credit", "insert"]
)
@pytest.mark.parametrize("amount", BAD)
def test_malformed_units_stop_before_the_first_row(operation, amount):
    """Invalid unit counts fail before any slot operation reaches the database."""
    conn = NO_QUERY
    values = {"cpu_milli": 1, "gpu": amount}
    with pytest.raises(ValueError):
        if operation == "reserve":
            slots.reserve_resource_slots(conn, HOLD.host, values)
        elif operation == "release":
            slots.release_resource_slots(conn, HOLD.host, values)
        elif operation in {"prepare", "credit"}:
            slots.SlotLocks(conn).prepare(
                HOLD.host, values, debit=operation == "prepare"
            )
        else:
            slots.insert_hold(conn, replace(HOLD, units=amount))


@pytest.mark.parametrize(
    "ttl", [0, -1, True, "1", float("nan"), float("inf"), 1e40, 10**330]
)
def test_bad_ttl_does_not_install_a_hold(ttl):
    """Invalid lease durations raise ValueError before the first SQL statement."""
    with pytest.raises(ValueError):
        slots.insert_hold(NO_QUERY, replace(HOLD, ttl_s=ttl))


@pytest.mark.parametrize("field", ["resource", "host", "holder"])
@pytest.mark.parametrize("value", ["", "  ", 19, "x\x00y"])
def test_malformed_hold_name(field, value):
    """A hold requires a valid resource name, host and holder."""
    with pytest.raises(ValueError):
        slots.insert_hold(NO_QUERY, replace(HOLD, **{field: value}))


@pytest.mark.parametrize("resource", ["", "  ", 12, "x\x00y", "x\ud800y"])
def test_malformed_resources_fail_before_sorting(resource):
    """Resource keys must contain valid text before the first SQL statement."""
    with pytest.raises(ValueError):
        slots.reserve_resource_slots(NO_QUERY, "maple", {"cpu_milli": 1, resource: 1})


def test_zero_is_a_touch_for_credit_only():
    """Only a zero release may touch the ledger without moving any units."""
    assert not slots.valid_debit("maple", {"gpu": 0})
    assert not slots.valid_debit("maple", {})
    assert slots.valid_debit("maple", {"gpu": 1})
    with pytest.raises(ValueError):
        slots.reserve_resource_slots(NO_QUERY, "maple", {"gpu": 0})
    with pytest.raises(AssertionError, match="reached the database"):
        slots.release_resource_slots(NO_QUERY, "maple", {"gpu": 0})


@pytest.mark.parametrize("invalid", [0, -1, True, "2", 2**63])
def test_claim_label_has_a_real_run(invalid):
    """A claim label requires a positive run ID within the database range."""
    with pytest.raises(ValueError):
        slots.claim_holder(invalid)


@pytest.mark.db
def test_negative_reservation_cannot_credit_another_job(store):
    """A negative GPU request leaves both the GPU debit and CPU balance intact."""
    store.sync_host_resource_slots("maple", {"gpu": 4, "cpu_milli": 1000})
    with store.pool.connection() as conn:
        assert slots.reserve_resource_slots(conn, "maple", {"gpu": 2})
        with pytest.raises(ValueError):
            slots.reserve_resource_slots(conn, "maple", {"cpu_milli": 5, "gpu": -1})
        rows = conn.execute(
            "SELECT resource,free FROM resource_slots WHERE host='maple'"
        ).fetchall()
        assert dict(rows) == {"gpu": 2, "cpu_milli": 1000}
        slots.release_resource_slots(conn, "maple", {"gpu": 2})
