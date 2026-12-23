"""An authorized close can end an abandoned local cancellation.

The earlier application operator path relies on an independent stop check.
The harness waits for its single bounded callback to return before asking the
operator to close a dead lease. A lease change cannot provide that evidence.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from precis.errors import BadInput, Unsupported
from precis.workers import claim_holds, job_types, run_state
from precis_jobrun import InitialLease, slots
from tests import test_job_swap_5 as app
from tests import test_jobrun_claim as claim

job_store_connection = app.job_store_connection
job_run_enabled = app.job_run_enabled
request_identity = app.request_identity
jobs = app.jobs
parent = app.parent
pytestmark = [
    pytest.mark.db,
    pytest.mark.usefixtures("job_run_enabled", "request_identity"),
]

LANE = "job_inproc"
HOST = claim.HOLDER.host
TOKEN = "synthetic_operator"
UNITS = {TOKEN: 1}


def _free(c):
    return c.execute(
        "SELECT free FROM resource_slots WHERE host=%s AND resource=%s", (HOST, TOKEN)
    ).fetchone()[0]


def _poll(c, cap=1):
    return claim._ids(
        claim._claim(
            c,
            executor=LANE,
            now=c.execute("SELECT clock_timestamp()").fetchone()[0],
            types={app.WORK},
            limits=claim.Limits({app.WORK: cap}, cap, {}),
            reclaim=False,
        )
    )


def _local(jobs, parent, monkeypatch):
    spec = job_types.get_job_type(app.WORK)
    assert spec is not None
    monkeypatch.setitem(
        job_types._REGISTRY,
        app.WORK,
        replace(spec, compatible_executors=frozenset({LANE})),
    )
    jobs.store.sync_host_resource_slots(HOST, {TOKEN: 2})
    return app._put(jobs, parent, executor=LANE)


def _invoke(ready, finish):
    ready.set()
    if not finish.wait(timeout=12):
        raise AssertionError("bounded callback did not receive stop")
    return "stopped"


@pytest.mark.parametrize("paid", [False, True], ids=["unpriced", "plain"])
def test_operator_can_settle_after_local_return_and_release_a_capped_lane(
    jobs, parent, job_store_connection, monkeypatch, paid
):
    """Operator cancellation after a local return frees the lane for a peer."""
    c = job_store_connection
    n = _local(jobs, parent, monkeypatch)
    peer = app._put(jobs, parent, executor=LANE)
    assert n != peer
    assert slots.reserve_resource_slots(c, HOST, UNITS)
    charged = None
    if paid:
        assert slots.reserve_resource_slots(c, HOST, UNITS)
        charged = {"host": HOST, "slots": UNITS}
    taken = app.jobrun.take(c, n, claim.HOLDER, claim.LEASE, reserved=charged)
    assert taken is not None
    c.commit()
    started, stop = Event(), Event()
    with ThreadPoolExecutor(1) as pool:
        invocation = pool.submit(_invoke, started, stop)
        try:
            assert started.wait(timeout=3)
            jobs.tag(id=n, add=["STATUS:cancel_requested"])
            assert app._run(c, n).state == "cancel_requested"
            with pytest.raises(BadInput, match="could not change"):
                jobs.tag(id=n, add=["STATUS:cancelled"])
            app.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
            c.commit()
            with c.transaction(force_rollback=True):
                assert _poll(c, cap=2) == [peer]
            assert app._run(c, peer).claim_generation == 0
            assert _poll(c) == [] and _free(c) == 1 - int(paid)
            assert app._run(c, n).reserved == charged
            assert not invocation.done()
        finally:
            stop.set()
        assert invocation.result(timeout=3) == "stopped"
    c.commit()
    receipt = jobs.tag(id=n, add=["STATUS:cancelled"])
    assert "STATUS:cancel_requested -> STATUS:cancelled" in receipt.body
    done = app._run(c, n)
    assert done.state == "cancelled" and done.reserved is None and _free(c) == 1
    assert not run_state.close(jobs.store, n, "cancelled", conn=c)
    assert app._run(c, n) == done and _free(c) == 1
    assert _poll(c) == [peer]
    assert app._run(c, peer).claim_generation == 1


def _records(c, n):
    return c.execute(
        "SELECT id, resource, units, holder, expires_at FROM resource_slot_holds WHERE holder = %s ORDER BY id",
        (slots.claim_holder(n),),
    ).fetchall()


@pytest.mark.parametrize("final", ["cancelled", "failed"])
@pytest.mark.parametrize("proof", ["renewable", "handle", "submitting"])
def test_operator_cannot_refund_outstanding_work_on_lease_expiry(
    jobs, parent, job_store_connection, monkeypatch, final, proof
):
    """A status change cannot establish how an issued invocation stopped."""
    c = job_store_connection
    n = _local(jobs, parent, monkeypatch)
    assert slots.reserve_resource_slots(c, HOST, UNITS)
    receipt = {"host": HOST, "slots": UNITS}
    if proof == "renewable":
        receipt = claim_holds.attach(c, n, receipt, claim.HOLDER, claim.LEASE)
        taken = claim_holds.take_renewable(
            c, n, InitialLease(holder=claim.HOLDER, lease=claim.LEASE, reserved=receipt)
        )
        assert taken is not None and _records(c, n)
    else:
        taken = app.jobrun.take(c, n, claim.HOLDER, claim.LEASE, reserved=receipt)
        assert taken is not None
        if proof == "handle":
            assert app.jobrun.handle_set(c, n, taken.claim, {"id": "local"})
        else:
            assert app.jobrun.data_put(c, n, {"submit_attempt": "before-handle"})
        assert app._run(c, n).launch_outstanding
    c.commit()
    if final == "cancelled":
        jobs.tag(id=n, add=["STATUS:cancel_requested"])
        assert app._run(c, n).state == "cancel_requested"
    app.fixtures.seed_run_fields(c, n, lease_until=claim.PAST)
    c.commit()
    before = app._run(c, n)
    held = _records(c, n)
    assert before.reserved == receipt and _free(c) == 1
    refusal = (
        pytest.raises(Unsupported, match="STATUS:failed")
        if final == "failed"
        else pytest.raises(BadInput, match="could not change")
    )
    with refusal:
        jobs.tag(id=n, add=["STATUS:" + final])
    assert app._run(c, n) == before
    assert _records(c, n) == held and _free(c) == 1
    assert run_state.close(jobs.store, n, final, force=True, conn=c)
    assert _free(c) == 2 and not _records(c, n)
    assert not run_state.close(jobs.store, n, final, conn=c)
    assert _free(c) == 2
