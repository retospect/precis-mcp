"""A replacement may continue a cancellation without starting new work."""

from datetime import timedelta

import pytest

from precis import jobrun
from precis.workers import claim_holds, run_state, state_runs
from precis.workers.executors import ssh_node
from tests import test_claim_hold_transfer as transfer
from tests import test_unified_worker_admission as cases
from tests.test_claim_callbacks import _snapshot
from tests.test_claim_detached import _ctx, _detached, _plugin
from tests.test_claim_hold_transfer import _restart
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CHUNK, HOST, _check, _take

node = cases.node
job_store_connection = cases.job_store_connection


def _hooks(seen):
    """Record each stop with the grant that sent it, and any launch at all."""
    stops: list[jobrun.Claim | None] = []
    launched: list[str] = []
    seen.spec.kill = lambda ctx, handle: stops.append(claim_holds.captured(ctx.meta))

    def forbid_submit(*_):
        launched.append("launched")
        return "second"

    seen.spec.submit = forbid_submit
    return stops, launched


def _cancel_orphaned(node, store, monkeypatch, stopped=False):
    """Cancel boot A's detached claim, then replace A on the same host."""
    c, gone = node
    n, first, old = _detached(node, store)
    assert state_runs.cancel(c, n) == ssh_node._CANCEL_REQUESTED
    c.commit()
    if stopped:
        assert not ssh_node._cancel_one(old)  # boot A sends its stop and stamps it
    asked = _get(c, n)
    assert asked.claim == first.claim and asked.handle_open
    fresh = _restart(c, monkeypatch)
    assert (fresh.host, fresh.process) == (gone.host, gone.process)
    assert fresh.boot != gone.boot
    return n, asked, old, fresh


def _regranted(c, n, was, rows, meta, holder):
    """A later generation for this boot over the same state, handle and debit."""
    run = _get(c, n)
    assert run.claimed_by == holder
    assert run.claim_generation > was.claim_generation
    assert claim_holds.captured(meta) == run.claim
    assert (run.state, run.handle, run.handle_open) == (was.state, "synthetic", True)
    assert (run.reserved, run.deadline, run.started_at) == (
        was.reserved,
        was.deadline,
        was.started_at,
    )
    now = transfer._rows(c)
    assert [r[:3] for r in now] == [r[:3] for r in rows]
    assert {r[0] for r in now} == set(run.reserved["hold_ids"])
    assert all(r[3:6] == (holder.host, holder.process, holder.boot) for r in now)
    assert all(r[6] > run.lease_until for r in now)
    cases._owed(c, CHUNK.requirements())
    assert jobrun.owns(c, n, run.claim)
    c.commit()
    return run


def test_cancel_takeover_moves_authority_and_keeps_the_intent(node, store, monkeypatch):
    """Cancellation takeover preserves the handle and holds while replacing the grant."""
    c, _ = node
    seen = _plugin(monkeypatch)
    stops, launched = _hooks(seen)
    n, asked, old, fresh = _cancel_orphaned(node, store, monkeypatch)
    rows = transfer._rows(c)
    c.commit()
    [(m, _, meta)] = ssh_node._cancelling_jobs(store, HOST)
    assert m == n
    taken = _regranted(c, n, asked, rows, meta, fresh)
    # Nothing else may poll, claim or debit it, and a second listing only reads.
    assert ssh_node._polling_jobs(store, HOST) == []
    assert _take(c, "simulation") == []
    c.commit()
    [(_, _, again)] = ssh_node._cancelling_jobs(store, HOST)
    assert claim_holds.captured(again) == taken.claim and _get(c, n) == taken
    before = _snapshot(c, n)
    c.commit()
    # Boot A's dispatch and its bare grant are spent.
    with monkeypatch.context() as late:
        late.setattr(run_state, "_holder", lambda: asked.claimed_by)
        assert not ssh_node._cancel_one(old)
        assert not ssh_node._cancel_terminalize(old, summary="late", released=True)
        assert ssh_node._poll_step(old) is False
    assert not claim_holds.renew(c, n, asked.claim, timedelta(hours=1))
    assert state_runs.finish(c, n, asked.claim, ssh_node._CANCELLED) is None
    c.commit()
    assert _snapshot(c, n) == before
    assert stops == launched == seen.polls == seen.released == []


@pytest.mark.parametrize("stopper", ["boot-a", "boot-b"])
def test_cancel_takeover_drives_the_cancellation_to_one_settlement(
    node, store, monkeypatch, stopper
):
    """Recovery avoids a duplicate stop and settles the cancellation once."""
    c, _ = node
    seen = _plugin(monkeypatch)
    stops, launched = _hooks(seen)
    n, asked, old, fresh = _cancel_orphaned(
        node, store, monkeypatch, stopped=stopper == "boot-a"
    )
    [(_, _, meta)] = ssh_node._cancelling_jobs(store, HOST)
    grant = _get(c, n).claim
    assert grant.holder == fresh and claim_holds.captured(meta) == grant
    c.commit()
    current = _ctx(store, n, meta)
    # One stop in total. Boot B sends it only when boot A never did.
    assert not ssh_node._cancel_one(current)
    assert stops == [asked.claim if stopper == "boot-a" else grant]
    mid = _get(c, n)
    assert (mid.state, mid.claim) == (ssh_node._CANCEL_REQUESTED, grant)
    assert mid.handle_open
    if stopper == "boot-a":
        assert mid.data["cancel_term_at"] == asked.data["cancel_term_at"]
    c.commit()
    assert ssh_node._cancel_terminalize(current, summary="cancelled", released=True)
    done = _get(c, n)
    assert done.state == ssh_node._CANCELLED and done.reserved is None
    assert done.handle == "synthetic" and not done.handle_open
    _check(c, fresh)
    c.commit()
    # A second settlement, by either boot's dispatch, finds nothing to do.
    for late in (current, old):
        assert not ssh_node._cancel_terminalize(late, summary="again", released=True)
        assert not ssh_node._cancel_one(late)
    assert ssh_node._cancelling_jobs(store, HOST) == []
    assert ssh_node._polling_jobs(store, HOST) == []
    assert _take(c, "simulation") == []
    assert _get(c, n) == done and seen.released == [grant]
    assert launched == seen.polls == [] and len(stops) == 1
    _check(c, fresh)


@pytest.mark.parametrize("case", ["absent", "expired", "short", "foreign"])
def test_cancel_takeover_needs_the_whole_live_reservation(
    node, store, monkeypatch, case
):
    """Missing, expired, insufficient or foreign holds prevent a replacement grant."""
    c, _ = node
    seen = _plugin(monkeypatch)
    stops, launched = _hooks(seen)
    n, asked, _, _ = _cancel_orphaned(node, store, monkeypatch)
    transfer._lose(c, case)
    rows = transfer._rows(c)
    c.commit()
    # Listed or not, boot B gets no grant it can drive with.
    for m, _, meta in ssh_node._cancelling_jobs(store, HOST):
        assert not ssh_node._cancel_one(_ctx(store, m, meta))
    assert ssh_node._polling_jobs(store, HOST) == []
    assert _take(c, "simulation") == []
    c.commit()
    assert (_get(c, n), transfer._rows(c)) == (asked, rows)
    cases._owed(c, CHUNK.requirements())
    assert stops == launched == seen.polls == seen.released == []


@pytest.mark.parametrize("cancelled", [False, True], ids=["poll", "cancel"])
def test_same_boot_reacquires_a_lapsed_grant_over_current_holds(
    node, store, monkeypatch, cancelled
):
    """The same boot can retake an expired run with live holds and invalidate the old grant."""
    c, holder = node
    seen = _plugin(monkeypatch)
    n, first, old = _detached(node, store)
    if cancelled:
        assert state_runs.cancel(c, n) == ssh_node._CANCEL_REQUESTED
    # A lease this short has lapsed by the next statement. The holds keep their margin.
    assert claim_holds.renew(c, n, first.claim, timedelta(microseconds=1))
    c.commit()
    lapsed, rows = _get(c, n), transfer._rows(c)
    assert not jobrun.owns(c, n, first.claim) and claim_holds.intact(c, lapsed)
    c.commit()
    listing = ssh_node._cancelling_jobs if cancelled else ssh_node._polling_jobs
    [(m, _, meta)] = listing(store, HOST)
    assert m == n
    again = _regranted(c, n, lapsed, rows, meta, holder)
    before = _snapshot(c, n)
    c.commit()
    # The first grant is stale for its dispatch and for bare writes alike.
    assert not ssh_node._cancel_terminalize(old, summary="late", released=True)
    assert ssh_node._poll_step(old) is False
    assert not claim_holds.renew(c, n, first.claim, timedelta(hours=1))
    assert state_runs.finish(c, n, first.claim, ssh_node._CANCELLED) is None
    c.commit()
    assert _snapshot(c, n) == before and seen.polls == seen.released == []
    current = _ctx(store, n, meta)
    if cancelled:
        assert ssh_node._cancel_terminalize(current, summary="cancelled", released=True)
        assert seen.released == [again.claim]
        _check(c, holder)
    else:
        assert ssh_node._poll_step(current) is False
        assert seen.polls == [again.claim]
        _check(c, holder, (n, CHUNK))


def test_a_cancel_after_poll_takeover_belongs_to_the_replacement(
    node, store, monkeypatch
):
    """Only the replacement grant can settle cancellation after poll takeover."""
    c, original = node
    seen = _plugin(monkeypatch)
    stops, launched = _hooks(seen)
    n, _, old = _detached(node, store)
    fresh = _restart(c, monkeypatch)
    [(_, _, polled)] = ssh_node._polling_jobs(store, HOST)
    assert state_runs.cancel(c, n) == ssh_node._CANCEL_REQUESTED
    c.commit()
    before = _snapshot(c, n)
    c.commit()
    with monkeypatch.context() as late:
        late.setattr(run_state, "_holder", lambda: original)
        assert not ssh_node._cancel_one(old)
        assert not ssh_node._cancel_terminalize(old, summary="late", released=True)
    assert _snapshot(c, n) == before
    c.commit()
    [(_, _, meta)] = ssh_node._cancelling_jobs(store, HOST)
    assert claim_holds.captured(meta) == claim_holds.captured(polled) == before[0].claim
    assert ssh_node._cancel_terminalize(
        _ctx(store, n, meta), summary="done", released=True
    )
    assert not stops and not launched and seen.released == [before[0].claim]
    _check(c, fresh)
