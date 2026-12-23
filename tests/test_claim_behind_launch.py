"""A dead run queued behind an unresolved launch must still be reclaimed.

The head run carries a fake launch record and never has a process. A claim
pass may not take it, refund it or wait on it. It also may not let that run
hide the reclaimable dead run behind it. Real claim path, no dispatch.
"""

from dataclasses import asdict, replace

import pytest

import precis_jobrun as runs
from precis import jobrun
from precis.jobrun import owner_hold
from precis.workers.admission import Footprint
from precis.workers.executors import _common
from tests import test_jobrun_claim as claim
from tests import test_unified_worker_admission as cases
from tests.test_claim_hold_transfer import _restart
from tests.test_unified_worker_admission import HOST, _queue, _take

node = cases.node
job_store_connection = cases.job_store_connection

SIM, LANE = cases.ROLES["simulation"]
# Three of these fit the host budget, so capacity never explains a refusal.
LIGHT = Footprint(cpu_milli=1000, mem_mb=2048)
NEED = LIGHT.requirements()
INTENT = {"submit_attempt": "1" * 32, "submit_started_at": 1.0, "submit_host": HOST}


def _claimed(c):
    number = _queue(c, "simulation", asdict(LIGHT))
    assert _take(c, "simulation") == [number]
    return number


def _fake_launch(c, number, holder, kind):
    """Record a launch the way a submitter would. No child is ever created."""
    assert jobrun.pin(c, number, HOST)
    if kind == "handle":
        assert jobrun.handle_set(c, number, holder, "synthetic")
    else:
        assert jobrun.data_put(c, number, dict(INTENT))
    run = claim._get(c, number)
    assert run.launch_outstanding and run.reserved["hold_ids"]


def _pass(c):
    """The pilot's ordinary claim. One worker, limit one, reclaim on."""
    rows = _common.claim_executor_jobs(
        c,
        executor=LANE,
        limit=1,
        node=HOST,
        reserve_host_id=HOST,
        check_job_type_requires=True,
        reclaim_stale_running=True,
        include_job_types=(SIM,),
    )
    return [row[0] for row in rows]


def _dead(c):
    where = jobrun.Where(executor=LANE, states=["running"], lease="dead")
    return {run.id for run in jobrun.runs(c, where)}


@pytest.mark.parametrize("kind", ["handle", "intent"])
@pytest.mark.parametrize("head", ["active", "locked", "stale"])
def test_dead_run_behind_an_unresolved_launch_is_reclaimed(
    node, store, monkeypatch, head, kind
):
    """Active and locked heads are skipped today. The stale head must be too."""
    c, holder = node
    first = _claimed(c)
    _fake_launch(c, first, holder, kind)
    second = _claimed(c)
    old = claim._get(c, second)
    assert first < second and not old.launch_outstanding
    c.commit()
    if head == "active":
        # Only the second lease lapses. The launch keeps its live owner.
        cases.fixtures.seed_run_fields(c, second, lease_until=claim.PAST)
    else:
        # Both claims die with their boot. The worker stayed away past the
        # hold margin, so no takeover can ever adopt the launch.
        holder = _restart(c, monkeypatch)
        ids = claim._get(c, first).reserved["hold_ids"]
        lost = c.execute(cases._EXPIRE, (ids, list(cases.CAP))).fetchall()
        assert dict(lost) == NEED
    c.commit()
    assert _dead(c) == ({second} if head == "active" else {first, second})
    kept = claim._get(c, first), cases._holds(c, first)
    assert kept[0].state == "running" and len(kept[1]) == len(NEED)
    cases._owed(c, NEED, NEED)  # both debits stand, so a third run would fit
    c.commit()
    with store.pool.connection() as peer:
        if head == "locked":
            assert jobrun.try_hold(peer, first) is not None  # a peer has the row
        c.execute("SET LOCAL lock_timeout = '5s'")  # a pass that waits fails
        picked = [number for _ in range(2) for number in _pass(c)]
        c.commit()
    assert picked == [second], "the unresolved launch hid the dead run behind it"
    # The head was never targeted. Same claim, launch record, holds and expiry.
    assert (claim._get(c, first), cases._holds(c, first)) == kept
    run = claim._get(c, second)
    assert run.state == "running" and run.claimed_by == holder
    assert run.reclaims == old.reclaims + 1
    assert run.claim_generation > old.claim_generation
    assert run.reserved["host"] == HOST and run.reserved["slots"] == NEED
    held = {row[0] for row in cases._holds(c, second)}
    assert held == set(run.reserved["hold_ids"])
    assert not held & set(old.reserved["hold_ids"])  # the dead debit went back
    # One debit per run. Nothing was reserved twice and nothing leaked.
    cases._owed(c, NEED, NEED)
    assert _pass(c) == []  # neither run is offered again


job_database = cases.fixtures.job_database
job_connection = cases.fixtures.job_connection


def test_reclaim_skips_all_tracked_heads_before_the_limit(job_connection):
    """Filter before locking. Still honour pins, owner holds, and older handles."""
    c = job_connection
    tracked = {"hold_ids": [1]}
    heads = [
        claim._running(c, dead=True, reserved=tracked, data={key: value})
        for key, value in (
            ("submit_started_at", 0),
            ("submit_attempt", "first"),
            ("submit_attempt", "second"),
        )
    ]
    assert all(claim._get(c, n).launch_outstanding for n in heads)
    blocked = claim._running(c, dead=True, thing=True)
    record = claim._get(c, blocked).record
    assert record is not None
    assert owner_hold.hold(c, [record], "paused", "writer") == 1
    claim._running(c, dead=True, job_type="other")
    claim._running(c, dead=True, executor="elsewhere")
    claim._running(c, dead=True, target_host="pine")
    local = claim._running(c, dead=True, target_host="maple")
    legacy = claim._running(c, reserved={"slots": {}})
    assert jobrun.handle_set(c, legacy, claim.HOLDER, "old")
    cases.fixtures.seed_run_fields(c, legacy, lease_until=claim.PAST)
    ready = claim._running(
        c,
        dead=True,
        reserved=tracked,
        data={"submit_attempt": None, "submit_started_at": None},
    )
    assert not claim._get(c, ready).launch_outstanding
    unpinned = runs.Restart(executor="lane", host=None, only_types=["alpha"])
    pinned = replace(unpinned, host="maple")
    assert runs.reclaimable(c, 0, unpinned) == []
    assert runs.reclaimable(c, 8, replace(pinned, only_types=[])) == []
    assert [r.id for r in runs.reclaimable(c, 2, unpinned)] == [legacy, ready]
    assert [r.id for r in runs.reclaimable(c, 2, pinned)] == [local, legacy]
    # Temporary exclusions leave a live handle and a charged run visible.
    filtered = replace(pinned, skip_inactive=(local, legacy, ready))
    assert [r.id for r in runs.reclaimable(c, 2, filtered)] == [legacy, ready]
    with pytest.raises(ValueError, match="nonnegative"):
        runs.reclaimable(c, -1, pinned)
