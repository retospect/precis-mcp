"""A refused waiting run can still own the reservation from a previous take."""

from dataclasses import asdict, replace

import pytest

import precis_jobrun as native
from precis import jobrun
from precis.content import bind
from precis.store import _resource_slots_ops as slots
from precis.workers import claim_offers
from precis.workers.executors import _common
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_unified_worker_admission import CHUNK, CODE, HOST, ROLES

job_store_connection = cases.job_store_connection
node = cases.node


def _yield_held(c, holder, role, renewable):
    """Use the public yield transition, which leaves release to the caller."""
    name, lane = ROLES[role]
    fp = CHUNK if role == "simulation" else CODE
    if renewable:
        number = cases._queue(c, role, asdict(fp))
        assert cases._take(c, role) == [number]
        cases._check(c, holder, (number, fp))
    else:
        units = {"gpu": 1} if role == "simulation" else {"account:synthetic": 1}
        number, created = jobrun.put(
            c, name, lane, "writer", params={}, due_at=claim.PAST
        )
        assert created and slots.reserve_resource_slots(c, HOST, units)
        assert jobrun.take(
            c, number, holder, claim.LEASE, reserved={"host": HOST, "slots": units}
        )
    assert jobrun.yield_run(c, number, claim._get(c, number).claim, claim.PAST)
    yielded = claim._get(c, number)
    assert yielded.reserved and yielded.state == "yielded"
    return yielded, fp


@pytest.mark.parametrize("role", sorted(ROLES))
@pytest.mark.parametrize("renewable", [True, False])
@pytest.mark.parametrize("later", [True, False])
def test_bad_yield_returns_the_old_debit_once_before_ranking(
    node, monkeypatch, role, renewable, later
):
    """A valid peer needs the unit held by the refused job to make progress."""
    c, holder = node
    stale, fp = _yield_held(c, holder, role, renewable)
    good = cases._queue(c, role, asdict(fp))
    if later:
        original = claim_offers.unavailable_programs

        def change(*args):
            refused = original(*args)
            assert stale.id not in refused
            cases.fixtures.seed_run_fields(c, stale.id, params=[])
            return refused

        with monkeypatch.context() as patch:
            patch.setattr(claim_offers, "unavailable_programs", change)
            assert cases._take(c, role) == [good]
    else:
        cases.fixtures.seed_run_fields(c, stale.id, params=[])
        assert cases._take(c, role) == [good]
    assert claim._get(c, stale.id) == replace(stale, reserved=None, params=[])
    cases._check(c, holder, (good, fp))
    assert cases._take(c, role) == []
    cases._check(c, holder, (good, fp))


@pytest.mark.parametrize("damage", ["lost", "attempt", "open", "valid", "handle"])
def test_a_possible_child_keeps_its_yielded_debit(node, damage):
    """A bad request never authorizes reuse of an uncertain SSH launch."""
    c, holder = node
    stale, fp = _yield_held(c, holder, "simulation", True)
    fields: dict[str, dict[str, object]] = {
        "lost": {"data": ["bad"]},
        "attempt": {"data": {**stale.data, "submit_attempt": "pending"}, "params": []},
        "open": {"handle_open": True, "handle": {"id": 7}, "params": []},
        "valid": {"data": {**stale.data, "submit_attempt": "pending"}},
        "handle": {"handle_open": True, "handle": {"id": 7}},
    }
    cases.fixtures.seed_run_fields(c, stale.id, **fields[damage])
    before = claim._get(c, stale.id)
    assert before.launch_outstanding
    holds = cases._holds(c, stale.id)
    good = cases._queue(c, "simulation", asdict(fp))
    assert cases._take(c, "simulation") == []
    assert claim._get(c, stale.id) == before
    assert holds and cases._holds(c, stale.id) == holds
    assert claim._get(c, good).reserved is None
    cases._owed(c, fp.requirements())


@pytest.mark.parametrize("malformed", [True, False])
def test_a_submit_mark_between_read_and_lock_keeps_the_debit(
    node, monkeypatch, malformed
):
    """Recheck a launch on the locked row before refunding or dispatching."""
    c, holder = node
    stale, fp = _yield_held(c, holder, "simulation", True)
    if malformed:
        cases.fixtures.seed_run_fields(c, stale.id, params=[])
    holds = cases._holds(c, stale.id)
    original = native.lock
    seen = []

    def mark_before_lock(connection, runs, *args, **kwargs):
        if stale.id in runs:
            assert jobrun.data_put(c, stale.id, {"submit_attempt": "started"})
            seen.append(stale.id)
        return original(connection, runs, *args, **kwargs)

    monkeypatch.setattr(native, "lock", mark_before_lock)
    assert cases._take(c, "simulation") == []
    assert seen == [stale.id]
    after = claim._get(c, stale.id)
    assert after.launch_outstanding and after.state == "yielded"
    assert after.reserved == stale.reserved
    assert cases._holds(c, stale.id) == holds
    cases._owed(c, fp.requirements())


def _poll(c, *, reclaim):
    name, lane = ROLES["coding"]
    return [
        row[0]
        for row in _common.claim_executor_jobs(
            c,
            executor=lane,
            limit=1,
            node=HOST,
            reserve_host_id=HOST,
            check_job_type_requires=True,
            reclaim_stale_running=reclaim,
            parent_not_paused=True,
            include_job_types=(name,),
        )
    ]


@pytest.mark.parametrize("dead", [False, True])
def test_a_malformed_row_cannot_bypass_a_paused_parent(node, dead):
    """Unreadable scratch data cannot confer a served-wait exception."""
    c, holder = node
    content = bind(c, actor="writer")
    parent = content.put("memory", title="paused owner")
    content.tag(parent.id, add=["waiting-for:test"])
    bad = cases._queue(c, "coding", asdict(CODE))
    assert cases._take(c, "coding") == [bad]
    stale = claim._get(c, bad)
    if dead:
        cases.fixtures.seed_run_fields(c, bad, lease_until=claim.PAST)
    else:
        assert jobrun.yield_run(c, bad, stale.claim, claim.PAST)
    cases.fixtures.seed_run_fields(c, bad, parent=parent.id, data=["bad"])
    before = claim._get(c, bad)
    good = cases._queue(c, "coding", asdict(CODE))
    assert _poll(c, reclaim=True) == []
    assert claim._get(c, bad) == before
    cases._owed(c, CODE.requirements())
    content.tag(parent.id, remove=["waiting-for:test"])
    assert _poll(c, reclaim=True) == [good]
    assert claim._get(c, bad).reserved is None
    cases._check(c, holder, (good, CODE))


def test_reclaim_off_never_clears_a_rejected_reservation(node):
    """Only a reclaiming pass can decide whether to reuse the units."""
    c, holder = node
    stale, fp = _yield_held(c, holder, "coding", True)
    cases.fixtures.seed_run_fields(c, stale.id, params=[])
    before = claim._get(c, stale.id)
    good = cases._queue(c, "coding", asdict(fp))
    assert _poll(c, reclaim=False) == []
    assert claim._get(c, stale.id) == before
    cases._owed(c, fp.requirements())
    assert _poll(c, reclaim=True) == [good]
    cases._check(c, holder, (good, fp))


@pytest.mark.parametrize("renewable", [True, False])
def test_reclaim_off_never_overwrites_a_valid_reservation(node, renewable):
    """Both the retained hold IDs and a bare debit belong to the old take."""
    c, holder = node
    stale, _ = _yield_held(c, holder, "coding", renewable)
    holds = cases._holds(c, stale.id)
    c.execute(
        "UPDATE resource_slots SET free=free+capacity,capacity=2*capacity WHERE host=%s",
        (HOST,),
    )
    balances = c.execute(
        "SELECT resource,free FROM resource_slots WHERE host=%s ORDER BY 1", (HOST,)
    ).fetchall()
    assert _poll(c, reclaim=False) == []
    assert claim._get(c, stale.id) == stale
    assert cases._holds(c, stale.id) == holds
    assert (
        c.execute(
            "SELECT resource,free FROM resource_slots WHERE host=%s ORDER BY 1", (HOST,)
        ).fetchall()
        == balances
    )
    assert _poll(c, reclaim=True) == [stale.id]
    current = claim._get(c, stale.id)
    assert current.claim_generation == 2
    from precis.workers import state_runs

    assert state_runs.finish(c, stale.id, current.claim, "succeeded")
    assert not cases._holds(c, stale.id)
    assert not c.execute(
        "SELECT 1 FROM resource_slots WHERE host=%s AND free<>capacity", (HOST,)
    ).fetchall()


def test_reclaim_off_checks_reservation_again_on_locked_row(node, monkeypatch):
    """With reclaim off, a yield between read and lock preserves its debit."""
    c, holder = node
    name, lane = ROLES["coding"]
    n, created = jobrun.put(c, name, lane, "writer", params={}, due_at=claim.PAST)
    assert created
    original = native.lock
    observed = []

    def yielded_before_lock(connection, runs, *args, **kwargs):
        if n in runs:
            units = {"gpu": 1}
            assert slots.reserve_resource_slots(c, HOST, units)
            taken = jobrun.take(
                c, n, holder, claim.LEASE, reserved={"host": HOST, "slots": units}
            )
            assert taken and jobrun.yield_run(c, n, taken.claim, claim.PAST)
            observed.append(claim._get(c, n))
        return original(connection, runs, *args, **kwargs)

    monkeypatch.setattr(native, "lock", yielded_before_lock)
    assert _poll(c, reclaim=False) == []
    assert observed == [claim._get(c, n)]
    cases._owed(c, {"gpu": 1})


@pytest.mark.parametrize("renewable", [True, False])
def test_cancelling_a_yielded_run_refunds_once(node, renewable):
    """Cancel frees the yielded run's holds and debit, and a second cancel refunds nothing more."""
    from precis.workers import state_runs

    c, holder = node
    stale, _ = _yield_held(c, holder, "coding", renewable)
    assert state_runs.cancel(c, stale.id) == "cancelled"
    assert claim._get(c, stale.id).reserved is None
    assert not cases._holds(c, stale.id)
    cases._owed(c)
    assert slots.reserve_resource_slots(c, HOST, {"account:synthetic": 1})
    state_runs.cancel(c, stale.id)
    cases._owed(c, {"account:synthetic": 1})
