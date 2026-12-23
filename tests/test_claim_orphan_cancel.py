"""A cancel orphaned by a dead worker with no child ends as cancelled, once.

A coding run cancelled while its in-process worker died, or a simulation chunk
cancelled before any submit intent, holds a debit that no child can ever return.
The replacement boot's ordinary pass must cancel that run and refund it once.
Dispatch, submit, stop and reconcile are recording seams. No child ever executes.
"""

from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from precis import jobrun
from precis.jobrun import Holder
from precis.workers import state_runs
from precis.workers.executors import job_inproc, ssh_node
from tests import test_claim_hold_transfer as transfer
from tests import test_claim_spawn as processes
from tests import test_unified_worker_admission as cases
from tests.test_claim_callbacks import _snapshot
from tests.test_claim_detached import _plugin
from tests.test_claim_spawn import CHILD
from tests.test_jobrun_claim import PAST, _get
from tests.test_unified_worker_admission import CODE, HOST, _queue, _take

node = cases.node
job_store_connection = cases.job_store_connection
launch = processes.launch

PASS = {
    "coding": job_inproc.run_job_inproc_pass,
    "simulation": ssh_node.run_ssh_node_pass,
}
FOOT = {"coding": CODE, "simulation": CHILD}


@pytest.fixture
def seams(monkeypatch):
    """Record every dispatch, submit and stop. Reconcile stays uncertain."""
    monkeypatch.setenv("PRECIS_NODE", HOST)
    seen = _plugin(monkeypatch)
    seen.started, seen.stops = [], []
    seen.spec.submit = lambda *_: seen.started.append("submit")
    seen.spec.kill = lambda ctx, handle: seen.stops.append(handle)
    seen.spec.reconcile = lambda ctx: None
    original = job_inproc.get_job_type
    registered = original("synthetic_coding")
    assert registered is not None
    coding = replace(
        registered, dispatch=lambda ctx, spec: seen.started.append("dispatch")
    )
    monkeypatch.setattr(
        job_inproc,
        "get_job_type",
        lambda name: coding if name == coding.name else original(name),
    )
    return seen


def _refunded(ledger, run):
    """The ledger with exactly this run's hold rows gone and its units free again."""
    ids, units = set(run.reserved["hold_ids"]), run.reserved["slots"]
    holds = [row for row in ledger[0] if row[0] not in ids]
    return holds, [(name, free + units.get(name, 0)) for name, free in ledger[1]]


@pytest.mark.parametrize("bystander", ["pending", "handle"])
@pytest.mark.parametrize("lane", ["coding", "simulation"])
def test_replacement_pass_cancels_and_refunds_the_orphan_once(
    launch, store, monkeypatch, seams, lane, bystander
):
    """Recovery cancels the orphan once, returns its charge and starts no work."""
    c, other = launch.c, launch.run.id
    if bystander == "handle":
        assert ssh_node._persist_detached_handle(c, other, launch.meta, None, "running")
    assert state_runs.cancel(c, other) == "cancel_requested"
    if lane == "coding":
        number = launch.peer.id  # its worker dies inside the in-process dispatch
    else:
        number = _queue(c, "simulation", asdict(CHILD))
        assert _take(c, "simulation") == [number]  # claimed and never submitted
    assert state_runs.cancel(c, number) == "cancel_requested"
    asked = _get(c, number)
    assert not asked.launch_outstanding and asked.reserved["hold_ids"]
    c.commit()
    fresh = transfer._restart(c, monkeypatch)
    assert asked.claimed_by is not None and fresh.boot != asked.claimed_by.boot
    # Each entry owns one executor. The other executor's row is never its business.
    foreign = launch.run.id if lane == "coding" else launch.peer.id
    c.commit()
    same, before = _snapshot(c, foreign)[:3], launch.ledger()
    for _ in range(2):  # the second pass finds nothing left to settle or refund
        c.commit()
        PASS[lane](store)
        done, held = _get(c, number), _get(c, other)
        assert done.state == "cancelled" and done.reserved is None
        assert done.finished_at is not None and not done.launch_outstanding
        assert launch.ledger() == _refunded(before, asked)
        assert held.state == "cancel_requested" and held.launch_outstanding
        assert held.reserved == launch.run.reserved
        assert held.handle_open == (bystander == "handle")
        assert _snapshot(c, foreign)[:3] == same
    if lane == "simulation":  # the existing takeover ran beside the settlement
        assert held.claimed_by == fresh
    stopped = ["running"] if (lane, bystander) == ("simulation", "handle") else []
    assert seams.started == [] and seams.stops == stopped
    c.commit()


@pytest.mark.parametrize("who", ["live", "elsewhere", "sibling"])
@pytest.mark.parametrize("lane", ["coding", "simulation"])
def test_a_live_or_foreign_cancel_is_left_to_its_own_worker(
    node, store, seams, lane, who
):
    """Two passes preserve a live cancellation owned here, remotely or by a sibling."""
    c, holder = node
    number = _queue(c, lane, asdict(FOOT[lane]))
    if who == "live":
        assert _take(c, lane) == [number]
    else:  # Keep a sibling identity or another host outside this pass.
        away = (
            Holder("another-node", holder.process, "boot-elsewhere")
            if who == "elsewhere"
            else Holder(HOST, "sibling", "other-boot")
        )
        assert jobrun.pin(c, number, away.host, was=_get(c, number).target_host)
        assert jobrun.take(c, number, away, timedelta(minutes=5)) is not None
    assert state_runs.cancel(c, number) == "cancel_requested"
    if who != "live":
        cases.fixtures.seed_run_fields(c, number, lease_until=PAST)
    c.commit()
    before, ledger = _snapshot(c, number), processes._ledger(store)
    c.commit()
    for run_pass in PASS.values():
        run_pass(store)
    assert _snapshot(c, number) == before and processes._ledger(store) == ledger
    assert seams.started == [] and seams.stops == []
    c.commit()
