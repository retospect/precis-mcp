"""An observation about one interrupted submit cannot dispose of its successor."""

from datetime import UTC, datetime, timedelta

import pytest

from precis import jobrun
from precis.testing.jobrun import seed_run_fields
from precis.workers import claim_holds, compute_launch
from precis.workers.executors import ssh_node
from precis.workers.job_types import Reconcile
from tests import test_claim_launch_hold_protection as sweep
from tests import test_unified_worker_admission as cases
from tests.test_claim_callbacks import _snapshot
from tests.test_claim_detached import SIM, _ctx, _plugin
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import HOST, _check

node = cases.node
job_store_connection = cases.job_store_connection
LEASE = timedelta(minutes=5)
PAST = datetime(2001, 1, 1, tzinfo=UTC)
REPLIES = [Reconcile(launched=False), Reconcile(handle="recovered"), None]


def _take(c, n, holder):
    seed_run_fields(c, n, lease_until=PAST)
    run = jobrun.take(c, n, holder, LEASE)
    assert run is not None
    c.commit()
    return run


def _unstructured(node):
    """Use the ordinary reclaim path for runs without a structured debit."""
    c, holder = node
    n, created = jobrun.put(c, SIM, "ssh_node", "writer", target_host=HOST, thing=True)
    assert created and jobrun.take(c, n, holder, LEASE)
    assert jobrun.data_put(c, n, dict(sweep.INTENT))
    c.commit()
    taken = _take(c, n, holder)
    assert taken.claim_generation == 2 and taken.reserved is None
    meta = ssh_node._run_meta(taken)
    assert claim_holds.captured(meta) == taken.claim
    return n, meta


@pytest.mark.parametrize("reply", REPLIES)
@pytest.mark.parametrize("change", ["grant", "attempt", "both"])
def test_changed_owner_or_launch_during_reconcile(
    node, store, monkeypatch, change, reply
):
    """A taken-over attempt or newer marker must survive all three observations."""
    c, holder = node
    n, meta = _unstructured(node)
    seen = _plugin(monkeypatch)
    states = []

    def observe(ctx):
        if change != "attempt":
            _take(c, n, holder)
        if change != "grant":
            jobrun.data_put(c, n, {"submit_attempt": "2" * 32})
        c.commit()
        states.append(_snapshot(c, n))
        c.commit()
        return reply

    seen.spec.reconcile = observe
    outcome = ssh_node._reconcile_mid_submit(store, n, "example", meta)
    assert states == [_snapshot(c, n)]
    assert seen.released == []
    assert outcome == "failed"


@pytest.mark.parametrize("reply", REPLIES)
def test_current_intent_is_observed_without_launch_privilege(
    node, store, monkeypatch, reply
):
    """Recover a handle, permit a proved non-launch, or preserve orphan evidence."""
    c, _ = node
    n, meta = _unstructured(node)
    seen = _plugin(monkeypatch)
    calls = []

    def observe(ctx):
        calls.append((ctx.watch_only, compute_launch.blocked()))
        return reply

    seen.spec.reconcile = observe
    outcome = ssh_node._reconcile_mid_submit(store, n, "example", meta)
    fresh = _get(c, n)
    if reply is None:
        assert outcome == "failed" and fresh.state == "failed"
        assert fresh.data["submit_attempt"] == sweep.INTENT["submit_attempt"]
        assert fresh.error and "outcome unknown" in fresh.error
    elif reply.handle:
        assert outcome == "adopted" and fresh.handle == reply.handle
        assert (
            fresh.handle_open
            and fresh.deadline
            and not fresh.data.get("submit_attempt")
        )
    else:
        assert outcome == "resubmit" and not fresh.launch_outstanding
    assert calls == [(True, True)] and seen.released == []
    assert not compute_launch.blocked()


def test_superseded_grant_never_enters_reconcile(node, store, monkeypatch):
    """A stale dispatch cannot ask a plugin to act on a newer generation."""
    c, holder = node
    n, meta = _unstructured(node)
    seen = _plugin(monkeypatch)
    calls = []
    seen.spec.reconcile = lambda ctx: calls.append(ctx.ref_id)
    _take(c, n, holder)
    before = _snapshot(c, n)
    c.commit()
    assert ssh_node._reconcile_mid_submit(store, n, "example", meta) == "failed"
    assert not calls and not seen.released
    assert _snapshot(c, n) == before


def test_sweep_before_submit_leaves_no_intent_or_child(node, store, monkeypatch):
    """A heartbeat refund between claim and dispatch stops the actual submit."""
    c, holder = node
    run = sweep._launch(node, "bare")
    ctx = _ctx(store, run.id, ssh_node._run_meta(run))
    seen = _plugin(monkeypatch)
    calls = []
    seen.spec.submit = lambda *_: calls.append("started")
    rows = sweep._expire(c, run)
    assert sweep._sweep(c, store) == len(rows) > 0
    before = _snapshot(c, run.id)
    c.commit()
    assert not ssh_node._run_one(ctx)
    assert not calls and not seen.released
    assert _snapshot(c, run.id) == before
    assert not _get(c, run.id).launch_outstanding
    _check(c, holder)
