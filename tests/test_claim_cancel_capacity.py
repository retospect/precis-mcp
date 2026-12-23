"""An outstanding cancellation still occupies its executor and type slots."""

import pytest

import precis_jobrun as jobs
from precis import jobapi
from precis.workers.executors import _common
from tests import test_jobrun_claim as cases

job_database = cases.job_database
job_connection = cases.job_connection
LANE = "job_inproc"
COST = {"mem_mb": 1024, "cpu_milli": 500}


def _cancel(c, effect):
    n = cases._running(c, executor=LANE)
    current = cases._get(c, n)
    if effect == "handle":
        assert jobs.handle_set(c, n, current.claim, {"pid": 42})
    elif effect == "submit":
        assert jobs.data_put(c, n, {"submit_attempt": "active"})
    assert jobs.cancel(c, n) == "cancel_requested"
    return cases._get(c, n)


def _next(c, dead):
    values = {"executor": LANE, "data": {"footprint_req": COST}}
    return cases._running(c, dead=True, **values) if dead else cases._put(c, **values)


@pytest.mark.parametrize("effect", ["inproc", "handle", "submit"])
@pytest.mark.parametrize("dead", [False, True], ids=["waiting", "restart"])
@pytest.mark.parametrize("cap", ["type", "lane"])
def test_a_request_to_cancel_does_not_make_room_for_another_attempt(
    job_connection, effect, dead, cap
):
    """A pending cancellation occupies a lane or type slot until completion."""
    c = job_connection
    current = _cancel(c, effect)
    peer = _next(c, dead)
    before = cases._get(c, peer)
    limits = (
        cases.Limits({"alpha": 1}, None, {})
        if cap == "type"
        else cases.Limits({}, 1, {})
    )

    def poll():
        return cases._claim(
            c,
            executor=LANE,
            types={"alpha"},
            limits=limits,
            restarts=(peer,) if dead else (),
        )

    assert poll().runs == []
    assert cases._get(c, current.id) == current
    assert cases._get(c, peer) == before
    if effect == "handle":
        assert jobs.handle_close(c, current.id)
    if effect == "submit":
        assert jobs.data_put(c, current.id, {"submit_attempt": None})
    assert jobs.finish(c, current.id, current.claim, jobs.Completion(state="cancelled"))
    assert cases._ids(poll()) == [peer]
    assert cases._get(c, peer).claim_generation == before.claim_generation + 1


def test_preflight_sees_pending_cancellation_only_in_its_own_host_and_lane(
    job_connection, monkeypatch
):
    """A pending cancellation counts toward its type cap only on its own host and lane."""
    c = job_connection
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    assert jobapi.on_run()
    current = _cancel(c, "handle")
    host = current.claim.holder.host
    assert _common._running_by_type(c, LANE, host, unavailable=(current.id,)) == {
        "alpha": 1
    }
    assert _common._running_by_type(c, LANE, "other") == {}
    assert _common._running_by_type(c, "another", host) == {}
