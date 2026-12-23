"""An unreadable receipt must not grant capacity or stall a healthy neighbour."""

from dataclasses import asdict
from datetime import UTC, datetime

import pytest

from precis import jobrun
from precis.store import _resource_slots_ops as slots
from precis.workers import claim_holds, state_runs, sweep_runs
from precis.workers.admission import Footprint
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.slot_expiry import expire
from tests.test_unified_worker_admission import HOST

job_store_connection = cases.job_store_connection
node = cases.node
NEED = {"account:synthetic": 1}
SMALL = Footprint(mem_mb=256, cpu_milli=250)


def _charged(c, holder, phase, *, renewable=False):
    """Make an ordinary debit, then retain it on a waiting or expired attempt."""
    name, lane = cases.ROLES["coding"]
    n, created = jobrun.put(c, name, lane, "writer", due_at=claim.PAST)
    assert created and slots.reserve_resource_slots(c, HOST, NEED)
    reserved = {"host": HOST, "slots": NEED}
    if renewable:
        reserved = claim_holds.attach(c, n, reserved, holder, claim.LEASE)
    acquired = jobrun.take(c, n, holder, claim.LEASE, reserved=reserved)
    assert acquired is not None
    if phase == "dead":
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    if phase in ("rejected", "waiting"):
        assert jobrun.yield_run(c, n, acquired.claim, claim.PAST)
    if phase == "rejected":
        cases.fixtures.seed_run_fields(c, n, params=[])
    return n, acquired.claim


def _damage(c, n, damage):
    old = claim._get(c, n)
    bad = {**old.reserved, **damage}
    cases.fixtures.seed_run_fields(c, n, reserved=bad)
    return claim._get(c, n)


@pytest.mark.parametrize("phase", ["waiting", "rejected", "dead"])
@pytest.mark.parametrize("units", [-1, 0, True, 1.0, "1", 2**31])
def test_bad_old_charge_does_not_block_a_healthy_pick(node, phase, units):
    """An invalid slot count on an old run leaves it unchanged while a healthy job is still taken."""
    c, holder = node
    n, _ = _charged(c, holder, phase)
    saved = _damage(c, n, {"slots": {"account:synthetic": units}})
    other = cases._queue(c, "coding", asdict(SMALL))
    assert cases._take(c, "coding") == [other]
    assert claim._get(c, n) == saved
    cases._owed(c, NEED, SMALL.requirements())


def test_missing_ids_after_a_structured_take_cannot_fund_a_plain_refund(node):
    """A yielded run missing hold IDs keeps its charge and holds on cancellation."""
    c, _ = node
    n = cases._queue(c, "coding", asdict(SMALL))
    grant = cases._one(c, "coding", n)
    assert jobrun.yield_run(c, n, grant, claim.PAST)
    saved = claim._get(c, n)
    holds = cases._holds(c, n)
    assert holds and saved.reserved["hold_ids"]
    plain = {k: v for k, v in saved.reserved.items() if k != "hold_ids"}
    cases.fixtures.seed_run_fields(c, n, reserved=plain)
    assert state_runs.cancel(c, n) is None
    assert cases._take(c, "coding") == []
    assert claim._get(c, n).reserved == plain
    assert cases._holds(c, n) == holds
    cases._owed(c, SMALL.requirements())


@pytest.mark.parametrize(
    "path",
    ["rejected", "dead", "retake", "cancel", "close", "finish", "refund", "sweep"],
)
def test_missing_ids_and_data_cannot_credit_an_outstanding_hold(node, path):
    """The immutable hold owner survives damage to both JSON documents."""
    c, _ = node
    n = cases._queue(c, "coding", asdict(SMALL))
    grant = cases._one(c, "coding", n)
    if path in {"rejected", "cancel", "retake"}:
        assert jobrun.yield_run(c, n, grant, claim.PAST)
    if path in {"dead", "close"}:
        cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    plain = dict(claim._get(c, n).reserved)
    ids = plain.pop("hold_ids")
    assert len(ids) == 2
    data = ["bad"] if path in {"rejected", "dead"} else {}
    cases.fixtures.seed_run_fields(c, n, reserved=plain, data=data)
    saved = claim._get(c, n)
    if path == "cancel":
        assert state_runs.cancel(c, n) is None
    elif path == "close":
        assert state_runs.close(c, n, "failed") is None
    elif path == "finish":
        assert state_runs.finish(c, n, grant, "succeeded") is None
    elif path == "refund":
        claim_holds.refund(c, n, plain)
    other = cases._queue(c, "coding", asdict(SMALL))
    assert cases._take(c, "coding") == [other]
    expire(c, *ids)
    slots.reclaim_expired_slot_holds(c, can_refund=claim_holds.can_refund_expired)
    cases._owed(c, SMALL.requirements(), SMALL.requirements())
    assert claim._get(c, n) == saved
    assert [row[0] for row in cases._holds(c, n)] == sorted(ids)


def test_unreadable_debit_does_not_hide_the_next_dead_claim(node):
    """A dead run with a negative slot count is skipped so the next expired claim is retaken."""
    c, holder = node
    bad, _ = _charged(c, holder, "dead")
    saved = _damage(c, bad, {"slots": {"account:synthetic": -1}})
    second = cases._queue(c, "coding", asdict(SMALL))
    first = jobrun.take(c, second, holder, claim.LEASE)
    assert first
    cases.fixtures.seed_run_fields(c, second, lease_until=claim.PAST)
    assert cases._take(c, "coding") == [second]
    assert claim._get(c, second).claim_generation == first.claim_generation + 1
    assert claim._get(c, bad) == saved
    cases._owed(c, NEED, SMALL.requirements())


@pytest.mark.parametrize(
    "change", ["cancel", "finish", "give_back", "park", "close", "sweep"]
)
def test_damage_refuses_settlement_and_keeps_the_receipt(node, change):
    """Settlement and sweep leave a run with a negative slot count and its debit unchanged."""
    c, holder = node
    phase = {"cancel": "waiting", "sweep": "dead", "close": "dead"}.get(change, "live")
    n, grant = _charged(c, holder, phase)
    saved = _damage(c, n, {"slots": {"account:synthetic": -1}})
    if change == "cancel":
        assert state_runs.cancel(c, n) is None
    elif change == "finish":
        assert state_runs.finish(c, n, grant, "succeeded") is None
    elif change == "give_back":
        assert not state_runs.give_back(c, n, grant)
    elif change == "park":
        assert not state_runs.park(c, n, grant, "parked")
    elif change == "close":
        assert state_runs.close(c, n, "failed") is None
    else:
        other = cases._queue(c, "coding", asdict(SMALL))
        assert jobrun.take(c, other, holder, claim.LEASE)
        cases.fixtures.seed_run_fields(c, other, lease_until=claim.PAST)
        ended = sweep_runs.fail_dead_leases(
            c, now=datetime.now(UTC), limit=1, error="expired"
        )
        assert [r.id for r in ended] == [other]
    assert claim._get(c, n) == saved
    cases._owed(c, NEED)


@pytest.mark.parametrize(
    "damage",
    [
        {"hold_ids": None},
        {"hold_ids": []},
        {"hold_ids": [1, 1]},
        {"hold_ids": [True]},
        {"hold_ids": ["one"]},
        {"hold_ids": [2**63]},
        {"hold_ids": -1},
        {"host": 3},
        {"host": " "},
        {"slots": []},
        {"slots": {"account:synthetic": True}},
    ],
)
def test_broken_hold_receipt_never_releases_an_original_debit(node, damage):
    """Cancellation preserves a waiting run with a malformed hold receipt."""
    c, holder = node
    n, _ = _charged(c, holder, "waiting", renewable=True)
    before = cases._holds(c, n)
    saved = _damage(c, n, damage)
    assert state_runs.cancel(c, n) is None
    assert claim._get(c, n) == saved
    assert cases._holds(c, n) == before
    cases._owed(c, NEED)


@pytest.mark.parametrize(
    "damage",
    [
        {"slots": {"account:synthetic": -1}},
        {"slots": {"account:synthetic": True}},
        {"hold_ids": [True]},
        {"hold_ids": [2**63]},
        {"hold_ids": ["x"]},
    ],
)
def test_invalid_receipt_is_rejected_before_delete(node, damage):
    """Refunding a live run with an invalid receipt deletes no holds and leaves the debit owed."""
    c, holder = node
    n, _ = _charged(c, holder, "live", renewable=True)
    saved = _damage(c, n, damage)
    before = cases._holds(c, n)
    claim_holds.refund(c, n, saved.reserved)
    assert cases._holds(c, n) == before
    cases._owed(c, NEED)


@pytest.mark.parametrize("phase", ["queued", "dead", "yielded"])
def test_missing_receipts_cannot_consume_the_whole_search_window(node, phase):
    """The first three missing receipts leave the next healthy run eligible for retake."""
    c, _ = node
    work = []
    for _i in range(4):
        n = cases._queue(c, "coding", asdict(SMALL))
        work.append((n, cases._one(c, "coding", n)))
    bad, (healthy, grant) = work[:-1], work[-1]
    for n, token in bad:
        if phase == "dead":
            cases.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
        else:
            assert jobrun.yield_run(c, n, token, claim.PAST)
        plain = dict(claim._get(c, n).reserved)
        assert plain.pop("hold_ids")
        cases.fixtures.seed_run_fields(c, n, reserved=plain, data={})
    if phase == "dead":
        cases.fixtures.seed_run_fields(c, healthy, lease_until=claim.PAST)
    elif phase == "queued":
        assert state_runs.give_back(c, healthy, grant)
    else:
        assert jobrun.yield_run(c, healthy, grant, claim.PAST)
    before = [(claim._get(c, n), cases._holds(c, n)) for n, _ in bad]
    assert cases._take(c, "coding") == [healthy]
    assert claim._get(c, healthy).claim_generation == 2
    assert [(claim._get(c, n), cases._holds(c, n)) for n, _ in bad] == before
    cases._owed(c, *[SMALL.requirements()] * len(work))


def test_sweep_cannot_pay_the_same_debit_before_or_after_the_run_lock(node, store):
    """Sweeps preserve expired holds whose receipt lost its IDs, even across cancellation."""
    from tests.test_claim_launch_hold_protection import _peer_sweep

    c, _ = node
    n = cases._queue(c, "coding", asdict(SMALL))
    grant = cases._one(c, "coding", n)
    assert jobrun.yield_run(c, n, grant, claim.PAST)
    original = claim._get(c, n)
    plain = dict(original.reserved)
    ids = plain.pop("hold_ids")
    expire(c, *ids)
    cases.fixtures.seed_run_fields(c, n, reserved=plain, data={})
    c.commit()
    try:
        # A committed damaged debit cannot be paid before settlement.
        assert _peer_sweep(c, store) == 0
        assert state_runs.cancel(c, n) is None
        # The second session also skips the still locked record.
        assert _peer_sweep(c, store) == 0
        c.commit()
        assert _peer_sweep(c, store) == 0
        assert claim._get(c, n).reserved == plain
        assert [row[0] for row in cases._holds(c, n)] == sorted(ids)
        cases._owed(c, SMALL.requirements())
    finally:
        # Restore the test's known evidence. Only a proven owner can refund.
        c.rollback()
        cases.fixtures.seed_run_fields(
            c, n, data=original.data, reserved=original.reserved
        )
        assert state_runs.cancel(c, n) == "cancelled"
        c.commit()
    assert _peer_sweep(c, store) == 0
    cases._owed(c)


def _lose_receipt(conn, receipt):
    """Preserve the live holds when both stored JSON documents are damaged."""
    number = cases._queue(conn, "coding", asdict(SMALL))
    grant = cases._one(conn, "coding", number)
    ids = claim._get(conn, number).reserved["hold_ids"]
    cases.fixtures.seed_run_fields(conn, number, reserved=receipt, data={})
    return grant, ids


@pytest.mark.parametrize("receipt", [None, ["bad"], 7, "lost"])
def test_non_object_receipt_cannot_renew_or_spend_a_debit(node, receipt):
    """A missing receipt cannot turn a charged run into a free grant."""
    c, _ = node
    grant, ids = _lose_receipt(c, receipt)
    n = grant.run
    before = claim._get(c, n)
    assert not claim_holds.current(c, n, grant)
    assert not claim_holds.renew(c, n, grant, claim.LEASE)
    assert state_runs.finish(c, n, grant, "succeeded") is None
    assert claim._get(c, n) == before
    assert [r[0] for r in cases._holds(c, n)] == sorted(ids)
    cases._owed(c, SMALL.requirements())


@pytest.mark.parametrize("receipt", [None, ["bad"], 7, "lost"])
@pytest.mark.parametrize("yielded", [True, False])
def test_sweep_keeps_charges_with_no_readable_receipt(node, receipt, yielded):
    """The expiry timer cannot authorize an unknown refund."""
    c, _ = node
    grant, ids = _lose_receipt(c, receipt)
    if yielded:
        assert jobrun.yield_run(c, grant.run, grant, claim.PAST)
    expire(c, *ids)
    before = cases._holds(c, grant.run)
    assert (
        slots.reclaim_expired_slot_holds(c, can_refund=claim_holds.can_refund_expired)
        == 0
    )
    assert cases._holds(c, grant.run) == before
    cases._owed(c, SMALL.requirements())


@pytest.mark.parametrize(
    "damage", ["ids", "host", "wrong_units", "extra", "duplicated"]
)
def test_sweep_compares_the_receipt_to_the_physical_holds(node, damage):
    """Plausible IDs or a forged dimension cannot pay a different debit."""
    c, _ = node
    n = cases._queue(c, "coding", asdict(SMALL))
    grant = cases._one(c, "coding", n)
    assert jobrun.yield_run(c, n, grant, claim.PAST)
    receipt = dict(claim._get(c, n).reserved)
    ids = receipt["hold_ids"]
    extra: dict[str, int] = {}
    if damage == "ids":
        receipt["hold_ids"] = [i + 12345 for i in ids]
    elif damage == "host":
        receipt["host"] = "other"
    elif damage == "wrong_units":
        c.execute("UPDATE resource_slot_holds SET units=units+1 WHERE id=%s", (ids[0],))
    elif damage == "duplicated":
        c.execute(
            "UPDATE resource_slot_holds SET resource='mem_mb',units=256 WHERE id=ANY(%s)",
            (ids,),
        )
    else:
        extra = NEED
        assert slots.reserve_resource_slots(c, HOST, extra)
        slots.insert_slot_hold(c, HOST, "account:synthetic", 1, f"claim:{n}", 600.0)
    cases.fixtures.seed_run_fields(c, n, reserved=receipt)
    expire(c, *(r[0] for r in cases._holds(c, n)))
    before = cases._holds(c, n)
    assert (
        slots.reclaim_expired_slot_holds(c, can_refund=claim_holds.can_refund_expired)
        == 0
    )
    assert state_runs.close(c, n, "failed") is None
    claim_holds.refund(c, n, receipt)
    assert cases._holds(c, n) == before
    cases._owed(c, SMALL.requirements(), extra)


def test_claim_label_has_one_canonical_spelling(node):
    """A lookalike owner cannot borrow a run's eligibility for a refund."""
    c, _ = node
    n = cases._queue(c, "coding", asdict(SMALL))
    cases._one(c, "coding", n)
    assert slots.reserve_resource_slots(c, HOST, NEED)
    wrong = slots.insert_slot_hold(
        c, HOST, "account:synthetic", 1, f"claim:0{n}", 600.0
    )
    assert slots.reserve_resource_slots(c, HOST, {"gpu": 1})
    plain = slots.insert_slot_hold(c, HOST, "gpu", 1, "ordinary", 600.0)
    expire(c, wrong, plain)
    assert (
        slots.reclaim_expired_slot_holds(c, can_refund=claim_holds.can_refund_expired)
        == 1
    )
    cases._owed(c, SMALL.requirements(), NEED)
