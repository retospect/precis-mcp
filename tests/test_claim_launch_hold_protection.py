"""Keep a detached job charged until the host can confirm its exit."""

from dataclasses import asdict

import psycopg
import pytest

from precis import jobapi, jobrun
from precis.store import _resource_slots_ops as ops
from precis.workers import claim_holds, reaper, state_runs
from precis.workers.executors import _common, ssh_node, ssh_recovery
from tests import test_claim_gates as gates
from tests import test_claim_hold_transfer as transfer
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import (
    _EXPIRE,
    CHUNK,
    CODE,
    HOST,
    SMALL,
    _check,
    _end,
    _holds,
    _one,
    _owed,
    _queue,
    _take,
)

job_store_connection = transfer.job_store_connection
node = transfer.node

INTENT = {"submit_attempt": "1" * 32, "submit_started_at": 1.0, "submit_host": HOST}
STRAY = {"vram_mb": 512}  # fits beside SMALL and belongs to no run
_PAST = (
    "UPDATE resource_slot_holds SET expires_at = now() - interval '1 second' "
    "WHERE id = %s"
)


def _launch(node, phase, fp=CHUNK):
    """Commit a claimed, pinned simulation run at one point of its launch.

    bare    nothing started
    intent  data.submit_attempt is stamped and no handle is recorded yet
    handle  the synthetic handle is open, as the baseline transfer tests start it
    """
    conn, holder = node
    number = _queue(conn, "simulation", asdict(fp))
    assert _take(conn, "simulation") == [number]
    assert jobrun.pin(conn, number, HOST)
    if phase == "intent":
        jobrun.data_put(conn, number, dict(INTENT))
    if phase == "handle":
        assert jobrun.handle_set(conn, number, holder, "synthetic")
    conn.commit()
    run = _get(conn, number)
    assert bool(run.handle_open) == (phase == "handle")
    assert ("submit_attempt" in (run.data or {})) == (phase == "intent")
    assert run.claimed_by == holder and run.reserved["slots"] == fp.requirements()
    return run


def _coding(node):
    """Commit running in-process coding work. It has no handle and no intent."""
    run = transfer._start(node, "coding")
    assert not run.handle_open and "submit_attempt" not in (run.data or {})
    return run


def _expire(conn, run):
    """Commit the expiry of every dimension. Return the rows the run still owns."""
    slots = run.reserved["slots"]
    lost = conn.execute(_EXPIRE, (run.reserved["hold_ids"], list(slots))).fetchall()
    assert dict(lost) == slots
    conn.commit()
    rows = _holds(conn, run.id)
    assert [row[0] for row in rows] == sorted(run.reserved["hold_ids"])
    return rows


def _stray(conn):
    """Commit an expired hold no run owns, with its own debit. Any pass reclaims it."""
    ((resource, units),) = STRAY.items()
    assert ops.reserve_resource_slots(conn, HOST, dict(STRAY))
    ident = ops.insert_slot_hold(conn, HOST, resource, units, f"{HOST}:stray", 600.0)
    conn.execute(_PAST, (ident,))
    conn.commit()


def _sweep(conn, store):
    """The heartbeat's committed TTL pass, with none of our locks or snapshots open."""
    conn.commit()
    return store.reclaim_expired_slot_holds(can_refund=claim_holds.can_refund_expired)


def _peer_sweep(conn, store):
    """One committed TTL pass on another backend. Waiting on any lock fails in 3 s."""
    with store.pool.connection() as peer, peer.transaction():
        assert peer.info.backend_pid != conn.info.backend_pid
        peer.execute("SET LOCAL lock_timeout = '3s'")
        return ops.reclaim_expired_slot_holds(
            peer, can_refund=claim_holds.can_refund_expired
        )


def _settle(conn, number):
    """Simulate the operator closing the run after confirming exit."""
    closed = state_runs.close(
        conn, number, "failed", error="exit confirmed", force=True
    )
    assert closed is not None and closed.state == "failed" and closed.reserved is None
    conn.commit()
    assert _holds(conn, number) == []


def test_coding_run_without_a_handle_loses_expired_holds_once(node, store):
    """Unprotected work keeps the baseline rule, so protection cannot starve the host."""
    c, holder = node
    code = _coding(node)
    sim = _queue(c, "simulation", asdict(CHUNK))
    c.commit()
    assert _take(c, "simulation") == []  # the live debit blocks the larger workload
    rows = _expire(c, code)
    assert _sweep(c, store) == len(rows)
    assert _holds(c, code.id) == []
    _owed(c)
    # Same identity and a live lease, yet the lost reservation fences success.
    assert state_runs.finish(c, code.id, code.claim, "succeeded") is None
    assert _get(c, code.id) == code
    sim_grant = _one(c, "simulation", sim)
    c.commit()
    _check(c, holder, (sim, CHUNK))
    _settle(c, code.id)  # nothing is left to refund
    for _ in range(2):
        assert _sweep(c, store) == 0
        _check(c, holder, (sim, CHUNK))
    _end(c, sim, sim_grant)
    _check(c, holder)


@pytest.mark.parametrize("phase", ["intent", "handle"])
def test_exit_hook_and_epoch_reaper_leave_expired_launch_holds_alone(
    node, store, monkeypatch, phase
):
    """Expired holds of a run with launch intent or handle survive the exit hook and the reaper."""
    c, old = node
    run = _launch(node, phase)
    rows = _expire(c, run)
    assert ops.delete_slot_holds_for_holder(c, f"{HOST}:42", old.boot) == 0
    c.commit()
    transfer._restart(c, monkeypatch)
    found = {hold.claim_id for hold in reaper._locate_slot_holds(store, 0)}
    assert found.isdisjoint(run.reserved["hold_ids"])
    for ident in run.reserved["hold_ids"]:
        stale = reaper.DeadHold(ident, old.boot, old.host, old.process, 7200)
        assert not reaper._reap_slot_hold(store, stale)
    assert _get(c, run.id) == run and _holds(c, run.id) == rows
    _owed(c, run.reserved["slots"])


@pytest.mark.parametrize("phase", ["intent", "handle"])
def test_sweep_keeps_expired_launch_holds_until_exit_is_confirmed(
    node, store, monkeypatch, phase
):
    """Sweeps preserve expired launch holds until operator closure releases them."""
    c, old = node
    run = _launch(node, phase)
    code = _queue(c, "coding", asdict(CODE))
    c.commit()
    debit = run.reserved["slots"]
    rows = _expire(c, run)
    # The worker is gone and nothing has replaced it.
    gates._advertise(c, {}, meta={"boot_ids": {}})
    c.commit()
    for _ in range(2):
        assert _sweep(c, store) == 0
        assert _holds(c, run.id) == rows  # kept, and still expired
        _owed(c, debit)
    # Kept rows grant no authority if the original worker resumes.
    assert not _common.renew_lease_if_mine(c, run.id, jobapi.run_meta(run), 3600)
    assert state_runs.finish(c, run.id, run.claim, "succeeded") is None
    c.commit()
    # A replacement boot can neither adopt the run nor claim it again.
    new = transfer._restart(c, monkeypatch)
    assert ssh_node._polling_jobs(store, HOST) == []
    assert _take(c, "simulation") == []
    assert _take(c, "coding") == []  # the second workload stays blocked
    c.commit()
    assert _get(c, run.id) == run and _holds(c, run.id) == rows
    waiting = _get(c, code)
    assert waiting.state == "queued" and waiting.reserved is None
    _owed(c, debit)
    _settle(c, run.id)
    _owed(c)
    code_grant = _one(c, "coding", code)
    for _ in range(2):  # a later pass finds nothing of the settled run to refund
        assert _sweep(c, store) == 0
        _check(c, new, (code, CODE))
    _end(c, code, code_grant)
    _check(c, new)


def test_claim_pass_cannot_reclaim_a_dead_run_with_a_started_launch_intent(
    node, monkeypatch
):
    """No sweep runs here. The claim pass alone must leave the reservation intact."""
    c, _ = node
    run = _launch(node, "intent")
    rows = _expire(c, run)
    new = transfer._restart(c, monkeypatch)
    for _ in range(2):
        assert _take(c, "simulation") == []
        c.commit()
        assert _get(c, run.id) == run and _holds(c, run.id) == rows
        _owed(c, run.reserved["slots"])
    _settle(c, run.id)
    _check(c, new)


@pytest.mark.parametrize("data", [["bad"], False, None])
@pytest.mark.parametrize("path", ["watch", "take", "sweep", "finish", "cancel"])
def test_unreadable_launch_cannot_free_the_original_debit(
    node, store, monkeypatch, data, path
):
    """Missing launch metadata cannot prove a charged attempt never ran."""
    from precis.testing.jobrun import seed_run_fields
    from precis.workers import run_state

    c, _ = node
    run = _launch(node, "intent")
    assert jobrun.data_put(c, run.id, {"spawn_attempt": INTENT["submit_attempt"]})
    assert _get(c, run.id).child_outstanding
    seed_run_fields(c, run.id, data=data)
    if path == "cancel":
        assert state_runs.cancel(c, run.id) == "cancel_requested"
    c.commit()
    before = _get(c, run.id)
    if path == "finish":
        assert state_runs.finish(c, run.id, run.claim, "succeeded") is None
        assert not state_runs.give_back(c, run.id, run.claim)
    elif path == "watch":
        assert not ssh_recovery.pending(before)
        assert not claim_holds.current(c, run.id, run.claim)
    elif path == "sweep":
        _expire(c, run)
        assert _sweep(c, store) == 0
    else:
        transfer._restart(c, monkeypatch)
        if path == "take":
            assert _take(c, "simulation") == []
        else:
            c.commit()
            run_state.settle_abandoned_cancels(store, "ssh_node")
            assert ssh_node._cancelling_jobs(store, HOST) == []
    assert _get(c, run.id) == before
    assert len(_holds(c, run.id)) == len(run.reserved["slots"])
    _owed(c, run.reserved["slots"])
    _settle(c, run.id)
    _owed(c)


@pytest.mark.parametrize("end", ["commit", "rollback"])
def test_sweep_skips_a_locked_run_and_rechecks_once_the_lock_ends(node, store, end):
    """A sweep skips a locked run and frees its holds only after rollback."""
    c, holder = node
    code = _coding(node)  # live peer on the same worker identity
    run = _launch(node, "bare", SMALL)
    rows = _expire(c, run)
    _stray(c)
    debit = run.reserved["slots"]
    _owed(c, debit, CODE.requirements(), STRAY)
    c.commit()
    # The worker locks its run and records the launch intent, not yet committed.
    locked = jobrun.hold(c, run.id)
    assert locked is not None and locked.claimed_by == holder
    jobrun.data_put(c, run.id, dict(INTENT))
    # The pass neither waits nor judges the run from its committed snapshot, and
    # it still reclaims the unrelated expired hold.
    assert _peer_sweep(c, store) == 1
    with store.pool.connection() as probe:
        assert probe.info.backend_pid != c.info.backend_pid
        assert _holds(probe, run.id) == rows
        _owed(probe, debit, CODE.requirements())
        # The run row was locked throughout that pass.
        with pytest.raises(psycopg.errors.LockNotAvailable), probe.transaction():
            probe.execute("SET LOCAL lock_timeout = '250ms'")
            jobrun.hold(probe, run.id)
    getattr(c, end)()
    kept = end == "commit"  # a recorded intent protects, a rolled back one does not
    assert _peer_sweep(c, store) == (0 if kept else len(rows))
    assert _holds(c, run.id) == (rows if kept else [])
    _owed(c, debit if kept else {}, CODE.requirements())
    assert ("submit_attempt" in (_get(c, run.id).data or {})) == kept
    c.commit()
    _settle(c, run.id)
    for _ in range(2):  # the live coding debit would expose any second refund
        c.commit()
        assert _peer_sweep(c, store) == 0
        _check(c, holder, (code.id, CODE))
    _end(c, code.id, code.claim)
    _check(c, holder)


def test_store_without_a_run_check_can_only_sweep_ordinary_expiry(node, store):
    """Generic storage cannot decide when a claim can relinquish its debit."""
    c, _ = node
    code = _coding(node)
    holds = _expire(c, code)
    _stray(c)
    assert store.reclaim_expired_slot_holds() == 1
    assert _holds(c, code.id) == holds
    _owed(c, CODE.requirements())
    _settle(c, code.id)
