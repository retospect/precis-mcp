"""Only the current SSH worker may drive a detached run or its callbacks."""

from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from precis import jobrun
from precis.workers import claim_holds, state_runs
from precis.workers.executors import ssh_node
from tests import test_unified_worker_admission as cases
from tests.test_claim_callbacks import _snapshot
from tests.test_claim_hold_transfer import _restart
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CHUNK, HOST, _check, _queue, _take

node = cases.node
job_store_connection = cases.job_store_connection

SIM = cases.ROLES["simulation"][0]
OPS = ["poll", "cancel", "persist"]


def _plugin(monkeypatch):
    """A detached job type that records calls and never touches a process."""
    seen = SimpleNamespace(polls=[], released=[], during=[])

    def poll(ctx, handle):
        seen.polls.append(claim_holds.captured(ctx.meta))
        while seen.during:
            seen.during.pop()()
        return False

    seen.spec = SimpleNamespace(
        name=SIM,
        submit=None,
        poll=poll,
        kill=None,
        reap=None,
        reconcile=None,
        wall_seconds=None,
        deadline_kill_meta=None,
        release=lambda ctx, handle: seen.released.append(
            claim_holds.captured(ctx.meta)
        ),
    )
    monkeypatch.setattr(ssh_node, "get_job_type", lambda name: seen.spec)
    return seen


def _ctx(store, n, meta):
    watch = bool(meta.pop("_watch_only", False))
    ctx = ssh_node._build_dispatch_context(store, n, "synthetic", meta)
    return replace(ctx, watch_only=watch)


def _detached(node, store):
    """First dispatch with an opaque handle, so no process is ever inspected."""
    c, holder = node
    n = _queue(c, "simulation", asdict(CHUNK))
    assert _take(c, "simulation") == [n]
    assert jobrun.pin(c, n, HOST)
    assert jobrun.handle_set(c, n, holder, "synthetic")
    c.commit()
    first = _get(c, n)
    old = _ctx(store, n, ssh_node._run_meta(first))
    assert claim_holds.captured(old.meta) == first.claim
    return n, first, old


def _retaken(node, store):
    """The same boot gives the run back and takes it again as a later grant."""
    c, holder = node
    n, first, old = _detached(node, store)
    assert jobrun.handle_close(c, n)
    assert state_runs.give_back(c, n, first.claim)
    c.commit()
    assert _take(c, "simulation") == [n]
    assert jobrun.handle_set(c, n, _get(c, n).claim, "synthetic")
    c.commit()
    latest = _get(c, n)
    assert first.claimed_by == latest.claimed_by == holder
    assert (first.claim_generation, latest.claim_generation) == (1, 2)
    return n, old, _ctx(store, n, ssh_node._run_meta(latest))


def _race(c, store, n, old, new, seen, op):
    """Run the superseded operation while the current poll is in its plugin."""
    before = _snapshot(c, n)
    c.commit()
    mid = []

    def late():
        if op == "poll":
            assert ssh_node._poll_step(old) is False
        elif op == "cancel":
            assert not ssh_node._cancel_terminalize(
                old, summary="late cancel", released=True, skip_reason="late"
            )
        else:
            with store.pool.connection() as conn:
                ssh_node._persist_detached_handle(conn, n, old.meta, seen.spec, "late")
                conn.commit()
        with store.pool.connection() as peer:
            mid.append(_snapshot(peer, n))

    seen.during.append(late)
    assert ssh_node._poll_step(new) is False
    assert mid == [before]
    assert seen.polls == [before[0].claim] and seen.released == []
    after = _get(c, n)
    assert after.claim == before[0].claim
    assert after.handle == "synthetic" and after.handle_open
    assert after.lease_until > before[0].lease_until


@pytest.mark.parametrize("op", OPS)
def test_superseded_dispatch_cannot_touch_a_same_boot_retake(
    node, store, monkeypatch, op
):
    """An earlier grant on the same boot loses poll, cancellation and write authority."""
    c, holder = node
    seen = _plugin(monkeypatch)
    n, old, new = _retaken(node, store)
    _race(c, store, n, old, new, seen, op)
    _check(c, holder, (n, CHUNK))


@pytest.mark.parametrize("op", OPS)
def test_replacement_holder_ends_the_first_dispatch(node, store, monkeypatch, op):
    """After a restart takeover, the first dispatch cannot poll, cancel or persist during a new poll."""
    c, _ = node
    seen = _plugin(monkeypatch)
    n, first, old = _detached(node, store)
    fresh = _restart(c, monkeypatch)
    [(m, _, meta)] = ssh_node._polling_jobs(store, HOST)
    taken = _get(c, n)
    assert m == n and taken.claimed_by == fresh
    assert taken.claim_generation > first.claim_generation
    assert taken.reserved == first.reserved
    assert claim_holds.captured(meta) == taken.claim
    _race(c, store, n, old, _ctx(store, n, meta), seen, op)
    _check(c, fresh, (n, CHUNK))


def test_cancel_listing_keeps_the_grant_and_settles_once(node, store, monkeypatch):
    """Only the current grant returned by the cancellation listing can settle the run."""
    c, holder = node
    seen = _plugin(monkeypatch)
    n, old, _ = _retaken(node, store)
    assert state_runs.cancel(c, n) == ssh_node._CANCEL_REQUESTED
    c.commit()
    held = _get(c, n)
    [(m, _, meta)] = ssh_node._cancelling_jobs(store, HOST)
    assert m == n and claim_holds.captured(meta) == held.claim
    before = _snapshot(c, n)
    c.commit()
    assert not ssh_node._cancel_terminalize(old, summary="late", released=True)
    assert _snapshot(c, n) == before and seen.released == []
    c.commit()
    current = _ctx(store, n, meta)
    assert ssh_node._cancel_terminalize(current, summary="cancelled", released=True)
    done = _get(c, n)
    assert done.state == ssh_node._CANCELLED and done.reserved is None
    assert not done.handle_open and seen.released == [held.claim]
    _check(c, holder)


def test_later_grant_persists_its_handle_past_a_superseded_attempt(
    node, store, monkeypatch
):
    """An old submit attempt changes nothing, and the current one stores its handle and deadline."""
    c, holder = node
    seen = _plugin(monkeypatch)
    n, old, new = _retaken(node, store)
    assert jobrun.data_put(c, n, {"submit_attempt": "second"})
    c.commit()
    old.meta["submit_attempt"], new.meta["submit_attempt"] = "first", "second"
    before = _snapshot(c, n)
    assert ssh_node._persist_detached_handle(c, n, old.meta, seen.spec, "late")
    assert _snapshot(c, n) == before
    assert ssh_node._persist_detached_handle(c, n, new.meta, seen.spec, "live")
    c.commit()
    run = _get(c, n)
    assert run.handle == "live" and run.handle_open and run.deadline is not None
    assert "submit_attempt" not in (run.data or {})
    assert run.claim == before[0].claim
    _check(c, holder, (n, CHUNK))


@pytest.mark.parametrize("operation", ["submit", "kill", "cancel", "duplicate"])
def test_dispatch_must_still_own_the_current_launch(
    node, store, monkeypatch, operation
):
    """A superseded dispatch or an open handle prevents further launch or cleanup."""
    c, holder = node
    seen = _plugin(monkeypatch)
    n, old, latest = _retaken(node, store)
    effects: list[str] = []

    def submit(*_):
        effects.append("launched")
        return "second"

    seen.spec.submit = submit
    seen.spec.kill = lambda *_: effects.append("killed")
    if operation == "cancel":
        assert state_runs.cancel(c, n) == ssh_node._CANCEL_REQUESTED
    if operation == "submit":
        assert jobrun.handle_close(c, n)
    c.commit()
    before = _snapshot(c, n)
    c.commit()

    if operation == "kill":
        assert not ssh_node._kill_and_terminalize(
            old, "synthetic", seen.spec, swept_tag="operator", summary="obsolete"
        )
    elif operation == "cancel":
        assert not ssh_node._cancel_one(old)
    else:
        assert not ssh_node._run_one(latest if operation == "duplicate" else old)
    assert effects == []
    assert seen.released == []
    assert _snapshot(c, n) == before
    if operation == "cancel":
        assert before[0].state == ssh_node._CANCEL_REQUESTED
        assert before[0].claimed_by == holder
        cases._owed(c, CHUNK.requirements())
    else:
        _check(c, holder, (n, CHUNK))


def test_latest_grant_publishes_one_intent_and_one_handle(node, store, monkeypatch):
    """Concurrent dispatches commit one intent and open one handle."""
    c, holder = node
    seen = _plugin(monkeypatch)
    n, _, _ = _retaken(node, store)
    assert jobrun.handle_close(c, n)
    c.commit()
    ctx = _ctx(store, n, ssh_node._run_meta(_get(c, n)))
    c.commit()
    launched = []

    def submit(ctx, spec):
        with store.pool.connection() as peer:
            run = _get(peer, n)
            assert run.claim == claim_holds.captured(ctx.meta)
            assert run.launch_outstanding
            launched.append(run.data["submit_attempt"])
        return "accepted"

    seen.spec.submit = submit
    assert not ssh_node._run_one(ctx)
    assert not ssh_node._run_one(ctx)
    assert launched == [ctx.meta["submit_attempt"]]
    result = _get(c, n)
    assert result.handle_open and result.handle == "accepted"
    assert result.deadline is not None
    assert "submit_attempt" not in result.data
    _check(c, holder, (n, CHUNK))


@pytest.mark.parametrize("cancel", [False, True])
def test_named_service_only_adopts_its_own_launch(node, store, monkeypatch, cancel):
    """Changing the assignment cannot take over a neighbour's work on this node."""
    c, _ = node
    _plugin(monkeypatch)
    n, first, _ = _detached(node, store)
    watch = ssh_node._polling_jobs
    if cancel:
        assert state_runs.cancel(c, n) == ssh_node._CANCEL_REQUESTED
        c.commit()
        watch = ssh_node._cancelling_jobs
    fresh = _restart(c, monkeypatch)
    original = _get(c, n)
    c.commit()
    sibling = "synthetic_other_ssh"
    spec = cases.job_types.get_job_type(SIM)
    assert spec is not None
    monkeypatch.setitem(
        cases.job_types._PLUGIN_SPECS, sibling, replace(spec, name=sibling)
    )
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", sibling)
    assert watch(store, HOST) == []
    assert _get(c, n) == original
    c.commit()

    # Suspension blocks new grants, but the original service can drain its work.
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", SIM)
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", SIM)
    [(m, _, meta)] = watch(store, HOST)
    taken = _get(c, n)
    assert m == n and taken.claimed_by == fresh
    assert taken.claim_generation > first.claim_generation
    assert taken.reserved == first.reserved
    assert claim_holds.captured(meta) == taken.claim
