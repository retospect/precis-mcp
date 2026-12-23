"""Resume a proven launch without resubmitting its child or refunding early."""

from contextlib import nullcontext
from datetime import timedelta

import pytest

from precis import jobrun
from precis.workers import claim_holds, state_runs
from precis.workers.executors import ssh_node
from precis.workers.job_types import Reconcile
from tests import test_claim_hold_transfer as transfer
from tests import test_claim_launch_hold_protection as protection
from tests import test_claim_spawn as processes
from tests import test_unified_worker_admission as cases
from tests.test_claim_detached import _plugin
from tests.test_claim_spawn import PID
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import HOST, _check

node = cases.node
job_store_connection = cases.job_store_connection
launch = processes.launch


def _setup(launch, monkeypatch, restart, cancel, *, started=True):
    c, n = launch.c, launch.run.id
    monkeypatch.setenv("PRECIS_NODE", HOST)
    seen = _plugin(monkeypatch)
    seen.launches = []
    seen.stops = []
    seen.reconciled = []
    seen.spec.submit = lambda *_: seen.launches.append("launched")
    seen.spec.kill = lambda ctx, handle: seen.stops.append(handle)
    if started:
        assert launch.spawn(launch.popen) == PID
    if cancel:
        assert state_runs.cancel(c, n) == "cancel_requested"
    if not restart:
        assert jobrun.data_put(
            c, n, {"submit_interrupted": protection.INTENT["submit_attempt"]}
        )
    c.commit()
    holder = transfer._restart(c, monkeypatch) if restart else launch.run.claimed_by
    return n, seen, holder


def _reconcile(seen, store, reply):
    def recover(ctx):
        seen.reconciled.append(claim_holds.captured(ctx.meta))
        assert ctx.meta["submit_attempt"] == protection.INTENT["submit_attempt"]
        assert ctx.meta["submit_host"] == HOST
        return reply

    seen.spec.reconcile = recover
    ssh_node._watch_in_flight(store, HOST)
    assert seen.launches == []


@pytest.mark.parametrize("restart", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
def test_one_child_is_recovered_without_a_second_submit(
    launch, store, monkeypatch, restart, cancel
):
    """Recovery adopts the existing handle and reservation without a second submission."""
    n, seen, holder = _setup(launch, monkeypatch, restart, cancel)
    c = launch.c
    _reconcile(seen, store, Reconcile(handle="recovered"))
    picked = _get(c, n)
    assert picked.claimed_by == holder and picked.claim_generation == 1 + int(restart)
    assert picked.handle_open and picked.handle == "recovered"
    assert picked.state == ("cancel_requested" if cancel else "running")
    assert picked.reserved == launch.run.reserved
    assert picked.child_outstanding and picked.deadline is not None
    assert (
        "submit_attempt" not in picked.data and "submit_interrupted" not in picked.data
    )
    assert seen.reconciled == [picked.claim]
    c.commit()
    _reconcile(seen, store, Reconcile(handle="second"))
    assert seen.reconciled == [picked.claim]
    assert _get(c, n).handle == "recovered"
    if cancel:
        assert seen.stops == ["recovered"] and not seen.polls
    else:
        assert not seen.stops and seen.polls and set(seen.polls) == {picked.claim}
    assert launch.ledger() == launch.before and len(launch.popen.seen) == 1
    assert jobrun.handle_close(c, n)
    assert state_runs.finish(c, n, picked.claim, "cancelled" if cancel else "succeeded")
    c.commit()
    _check(c, launch.peer.claimed_by, (launch.peer.id, cases.CODE))


@pytest.mark.parametrize("cancel", [False, True])
def test_uncertainty_retains_the_attempt_and_renews_until_proof(
    launch, store, monkeypatch, cancel
):
    """An unknown result keeps the submit attempt and reservation until a later handle is adopted."""
    n, seen, holder = _setup(launch, monkeypatch, True, cancel)
    c = launch.c
    _reconcile(seen, store, None)
    uncertain = _get(c, n)
    assert uncertain.claimed_by == holder and uncertain.claim_generation == 2
    assert uncertain.child_outstanding and not uncertain.handle_open
    assert uncertain.data["submit_attempt"] == protection.INTENT["submit_attempt"]
    assert seen.reconciled == [uncertain.claim]
    assert claim_holds.renew(c, n, uncertain.claim, timedelta(seconds=45))
    before = _get(c, n)
    c.commit()
    _reconcile(seen, store, None)
    held = _get(c, n)
    assert held.lease_until is not None and before.lease_until is not None
    assert held.lease_until > before.lease_until
    assert held.reserved == launch.run.reserved and held.claim == uncertain.claim
    assert held.state == ("cancel_requested" if cancel else "running")
    assert not seen.polls and not seen.stops and not seen.released
    c.commit()
    _reconcile(seen, store, Reconcile(handle="later"))
    assert _get(c, n).handle == "later"
    assert len(launch.popen.seen) == 1 and launch.ledger() == launch.before


@pytest.mark.parametrize("cancel", [False, True])
def test_proven_non_launch_returns_the_claim_to_normal_admission_or_cancel(
    launch, store, monkeypatch, cancel
):
    """A confirmed missing launch allows yield or cancellation and frees the reservation."""
    n, seen, holder = _setup(launch, monkeypatch, True, cancel, started=False)
    c = launch.c
    _reconcile(seen, store, Reconcile(launched=False))
    result = _get(c, n)
    assert result.state == ("cancelled" if cancel else "yielded")
    assert not result.launch_outstanding and result.reserved is None
    assert not seen.stops and not seen.polls and not seen.launches
    _check(c, launch.peer.claimed_by, (launch.peer.id, cases.CODE))


def test_a_concurrent_submit_is_left_alone_while_its_owner_is_live(
    launch, store, monkeypatch
):
    """A live submitter retains its run without a reconciliation attempt."""
    seen = _plugin(monkeypatch)
    seen.launches, seen.reconciled = [], []
    assert launch.spawn(launch.popen) == PID
    before = _get(launch.c, launch.run.id)
    launch.c.commit()
    _reconcile(seen, store, Reconcile(launched=False))
    assert _get(launch.c, launch.run.id) == before
    assert not seen.reconciled and not seen.polls


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("handle", [None, "conflicting"])
def test_negative_reconciliation_cannot_erase_a_consumed_launch(
    launch, store, monkeypatch, cancel, handle
):
    """Absence of the child's record can precede its very first write."""
    n, seen, _ = _setup(launch, monkeypatch, True, cancel)
    c = launch.c
    _reconcile(seen, store, Reconcile(handle=handle, launched=False))
    result = _get(c, n)
    assert result.child_outstanding and not result.handle_open
    assert result.claim_generation == 2 and result.reserved == launch.run.reserved
    assert result.state == ("cancel_requested" if cancel else "running")
    assert not seen.polls and not seen.stops and launch.ledger() == launch.before
    c.commit()
    _reconcile(seen, store, Reconcile(handle="original"))
    assert _get(c, n).handle == "original" and len(launch.popen.seen) == 1


@pytest.mark.parametrize("expired", [True, False])
def test_watch_contention_never_routes_an_interrupted_child_to_ordinary_reclaim(
    launch, store, monkeypatch, expired
):
    """Even a skipped host watch cannot send the run through fresh admission."""
    n, seen, _ = _setup(launch, monkeypatch, True, False)
    c = launch.c
    prior = _get(c, n)
    if expired:
        protection._expire(c, prior)
    before = protection._holds(c, n)
    c.commit()
    seen.spec.reconcile = lambda *_: seen.reconciled.append("unguarded")
    monkeypatch.setattr(ssh_node, "_watch_lock", lambda *_: nullcontext(False))
    for _ in range(2):
        assert ssh_node.run_ssh_node_pass(store)["claimed"] == 0
        assert _get(c, n) == prior and protection._holds(c, n) == before
        c.commit()
    assert not seen.reconciled and not seen.polls and not seen.launches
    assert len(launch.popen.seen) == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_unrecoverable_launch_warns_once_without_writing(
    launch, store, monkeypatch, caplog, restart, cancel
):
    """Report a lost debit to the operator even if this boot cannot write."""
    n, seen, _ = _setup(launch, monkeypatch, restart, cancel)
    c = launch.c
    prior = _get(c, n)
    before = protection._expire(c, prior)
    c.commit()
    expired = launch.ledger()
    assert expired[1:] == launch.before[1:]
    with caplog.at_level("WARNING", logger=ssh_node.__name__):
        for _ in range(3):
            _reconcile(seen, store, None)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "cannot verify reservation" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert f"run {n} " in warnings[0] and HOST in warnings[0]
    assert "child" in warnings[0]
    assert _get(c, n) == prior
    assert protection._holds(c, n) == before
    assert not seen.reconciled and not seen.polls and not seen.stops
    assert launch.ledger() == expired and len(launch.popen.seen) == 1


def test_repeated_reconciliation_does_not_report_loss_of_a_valid_debit(
    launch, store, monkeypatch, caplog
):
    """Three inconclusive checks preserve the charge without a reservation warning."""
    n, seen, _ = _setup(launch, monkeypatch, True, False)
    with caplog.at_level("WARNING", logger=ssh_node.__name__):
        for _ in range(3):
            _reconcile(seen, store, None)
    assert not any(
        "cannot verify reservation" in r.getMessage() for r in caplog.records
    )
    assert len(seen.reconciled) == 3
    assert _get(launch.c, n).reserved == launch.run.reserved
