"""Settlement must refuse when a physical dimension expires during a write."""

import pytest

import precis_jobrun as jobs
from precis.workers import state_runs
from tests import test_unified_worker_admission as cases
from tests.slot_expiry import expire
from tests.test_claim_hold_transfer import _rows, _start
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CODE

node = cases.node
job_store_connection = cases.job_store_connection


def _output_ids(c, run):
    return c.execute(
        "SELECT id FROM core.record WHERE type='job_result' AND root=%s ORDER BY id",
        (run.record,),
    ).fetchall()


@pytest.mark.parametrize("stage", ["result", "finish", "yield_run", "wait"])
def test_expiry_during_transition_rolls_back_results_state_and_refund(
    node, monkeypatch, stage
):
    """Hold expiry during settlement, parking or yield rolls back all pending effects."""
    c, holder = node
    run = _start(node, "coding")
    assert run.record and len(run.reserved["hold_ids"]) > 1
    original = _rows(c)
    assert not _output_ids(c, run)
    called = []
    operation = getattr(jobs, stage)

    def delayed(conn, number, proof, *args, **kwargs):
        assert number == run.id and proof == run.claim
        receipt = operation(conn, number, proof, *args, **kwargs)
        assert receipt
        called.append(receipt)
        # Reproduce time passing after an initially valid check. The last
        # physical dimension is short even though the row lease is still live.
        if len(called) == 1:
            expire(conn, max(run.reserved["hold_ids"]))
        return receipt

    monkeypatch.setattr(jobs, stage, delayed)
    returned: bool | jobs.Run | None
    if stage == "wait":
        returned = state_runs.park(c, run.id, run.claim, "parked")
    elif stage == "yield_run":
        returned = state_runs.give_back(c, run.id, run.claim)
    else:
        results = [{"type": "job_result", "text": text} for text in ("one", "two")]
        returned = state_runs.finish(c, run.id, run.claim, "succeeded", results=results)
    assert called and not returned
    assert len(called) == 1
    assert not _output_ids(c, run)
    assert _get(c, run.id) == run and _rows(c) == original
    cases._check(c, holder, (run.id, CODE))
