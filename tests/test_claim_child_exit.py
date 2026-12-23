"""A cancelled claim keeps its debit until its tracked child is proved gone.

An expired TERM or KILL grace, a refused signal and a kill hook that returned
or raised are not proof of exit. Only os.killpg and the identity read are
faked. No signal is sent and no child ever executes.
"""

import signal
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest

from precis import jobrun
from precis.workers import claim_holds, state_runs
from precis.workers.executors import ssh_node
from tests import test_claim_spawn as processes
from tests import test_unified_worker_admission as cases
from tests.test_claim_detached import _plugin
from tests.test_claim_spawn import PID
from tests.test_jobrun_claim import PAST, _get
from tests.test_unified_worker_admission import CODE, HOST, _check

node = cases.node
job_store_connection = cases.job_store_connection
launch = processes.launch

HANDLE = {"pid": PID, "pgid": PID}  # no boot_id, so the orphan reaper never lists it
DENIED = (signal.SIGTERM, signal.SIGKILL)
# Kill hook behaviour, then the signals the fake group refuses with EPERM.
STOPS = {
    "sigterm_ignored": (None, ()),
    "kill_hook_ineffective": ("returns", ()),
    "kill_hook_raises": ("raises", ()),
    "signals_denied": (None, DENIED),
    "probe_denied": (None, (0, *DENIED)),
}


class _Group:
    """Stand-in for os.killpg. Records each call and reaches no real process."""

    def __init__(self, deny):
        self.alive, self.deny, self.sent = True, set(deny), []

    def __call__(self, pgid, sig):
        self.sent.append((pgid, int(sig)))
        if not self.alive:
            raise ProcessLookupError(pgid)
        if sig in self.deny:
            raise PermissionError(pgid)


def _cancelling(launch, monkeypatch, hook=None, deny=(), *, request="cancel"):
    """The claimed chunk with a tracked live child, then an operator cancel."""
    c, n = launch.c, launch.run.id
    monkeypatch.setenv("PRECIS_NODE", HOST)
    # With no grace, every later pass is already past the TERM and KILL waits.
    monkeypatch.setattr(ssh_node, "_CANCEL_KILL_GRACE_S", 0.0)
    monkeypatch.setattr(ssh_node, "_detached_identity_reason", lambda handle: None)
    group = _Group(deny)
    monkeypatch.setattr("os.killpg", group)
    seen = _plugin(monkeypatch)
    stops = []

    def kill(ctx, handle):
        stops.append((claim_holds.captured(ctx.meta), handle))
        if hook == "raises":
            raise RuntimeError("stop failed")

    seen.spec.kill = kill if hook else None
    assert launch.spawn(launch.popen) == PID
    processes._babysit_done()
    assert ssh_node._persist_detached_handle(c, n, launch.meta, None, HANDLE)
    if request == "operator":
        assert jobrun.data_put(c, n, {"kill_requested": True})
    elif request == "deadline":
        assert jobrun.deadline(c, n, PAST, launch.run.claim)
    else:
        assert state_runs.cancel(c, n) == ssh_node._CANCEL_REQUESTED
    c.commit()
    run = _get(c, n)
    assert run.child_outstanding and run.handle == HANDLE and run.handle_open
    assert launch.ledger() == launch.before
    return SimpleNamespace(
        n=n, grant=run.claim, reserved=run.reserved, group=group, seen=seen, stops=stops
    )


def _debit(c, job):
    """The claim's own hold rows, read by the ids its reservation recorded."""
    return c.execute(
        "SELECT id, resource, units, expires_at FROM resource_slot_holds "
        "WHERE id = ANY(%s) AND holder = %s ORDER BY id",
        (job.reserved["hold_ids"], f"claim:{job.n}"),
    ).fetchall()


def _watch(launch, store, job, settled=0):
    """One real watch pass over committed state, then the run and its hold rows."""
    launch.c.commit()  # the pass uses pool connections and skips locked rows
    counts = ssh_node._watch_in_flight(store, HOST)
    run, rows = _get(launch.c, job.n), _debit(launch.c, job)
    assert counts == (settled, 0), f"the pass returned {counts} at {run.state}"
    return run, rows


def _held(launch, job, run, rows):
    """Nothing settled. Same grant, open handle, whole reservation, same ledger."""
    assert run.state == ssh_node._CANCEL_REQUESTED and run.finished_at is None
    assert run.claim == job.grant and run.reserved == job.reserved
    assert run.handle == HANDLE and run.handle_open and run.child_outstanding
    assert [r[0] for r in rows] == sorted(job.reserved["hold_ids"])
    assert launch.ledger() == launch.before, "the debit moved while the child lived"
    assert job.seen.released == []


def _settled(launch, store, job):
    """A verified exit settles once. Later passes find nothing and refund nothing."""
    run, rows = _watch(launch, store, job, settled=1)
    assert run.state == ssh_node._CANCELLED and run.reserved is None
    assert run.handle == HANDLE and not run.handle_open and not run.child_outstanding
    assert rows == [] and job.seen.released == [job.grant]
    for _ in range(2):  # the coding debit would expose a second refund
        _check(launch.c, job.grant.holder, (launch.peer.id, CODE))
        again, _ = _watch(launch, store, job)
        assert (again.state, again.reserved) == (ssh_node._CANCELLED, None)
    assert ssh_node._cancelling_jobs(store, HOST) == []
    assert job.seen.released == [job.grant]
    _check(launch.c, job.grant.holder, (launch.peer.id, CODE))


@pytest.mark.parametrize("stop", list(STOPS))
def test_live_child_keeps_its_debit_past_every_grace_and_failed_stop(
    launch, store, monkeypatch, stop
):
    """Failed stop attempts preserve the grant and debit until the process group exits."""
    hook, deny = STOPS[stop]
    job = _cancelling(launch, monkeypatch, hook, deny)
    for _ in range(4):  # the stop, the KILL, the grace after the KILL, one more
        _held(launch, job, *_watch(launch, store, job))
    assert {pgid for pgid, _ in job.group.sent} == {PID}
    assert bool(job.stops) == bool(hook)
    assert all(sent == (job.grant, HANDLE) for sent in job.stops)
    job.group.alive = False  # only now is the whole group provably gone
    _settled(launch, store, job)


@pytest.mark.parametrize("stop", ["sigterm_ignored", "kill_hook_raises"])
def test_continuing_cancel_renews_the_grant_and_the_same_holds(
    launch, store, monkeypatch, stop
):
    """Each unsettled cancel pass extends the lease and the same hold rows beyond it."""
    job = _cancelling(launch, monkeypatch, *STOPS[stop])
    c = launch.c
    for step in ("stop", "KILL"):  # neither pass may settle, so each must renew
        # A short lease makes the renewal visible. It cannot lapse within one pass.
        assert claim_holds.renew(c, job.n, job.grant, timedelta(seconds=45))
        before, old = _get(c, job.n), _debit(c, job)
        run, rows = _watch(launch, store, job)
        _held(launch, job, run, rows)
        assert run.lease_until is not None and before.lease_until is not None
        assert run.lease_until > before.lease_until, f"the {step} pass did not renew"
        assert [r[:3] for r in rows] == [r[:3] for r in old]
        assert all(new[3] > was[3] for new, was in zip(rows, old, strict=True))
        assert all(r[3] > run.lease_until for r in rows)
        assert jobrun.owns(c, job.n, job.grant)
    job.group.alive = False
    _settled(launch, store, job)


@pytest.mark.parametrize(
    "stops_sent", [0, 1, 2], ids=["at_once", "after_term", "after_kill"]
)
def test_verified_exit_settles_the_cancel_once(launch, store, monkeypatch, stops_sent):
    """Control. ESRCH from the probe of a verified group is the proof of exit."""
    job = _cancelling(launch, monkeypatch)
    for _ in range(stops_sent):
        _held(launch, job, *_watch(launch, store, job))
    job.group.alive = False
    _settled(launch, store, job)
    signals = [sig for _, sig in job.group.sent if sig]
    assert signals == [signal.SIGTERM, signal.SIGKILL][:stops_sent]


@pytest.mark.parametrize("reason", ["operator", "deadline"])
@pytest.mark.parametrize("hook", ["returns", "raises", None])
def test_stop_request_keeps_charging_until_the_tracked_group_exits(
    launch, store, monkeypatch, reason, hook
):
    """Stop delivery and hook completion do not establish group exit."""
    job = _cancelling(launch, monkeypatch, hook, request=reason)
    c = launch.c
    assert claim_holds.renew(c, job.n, job.grant, timedelta(seconds=45))
    before = _get(c, job.n)
    for _ in range(2):
        run, rows = _watch(launch, store, job)
        assert run.state == "running" and run.claim == job.grant
        assert run.child_outstanding and run.handle_open
        assert run.reserved == job.reserved and job.seen.released == []
        assert run.lease_until is not None and before.lease_until is not None
        assert run.lease_until > before.lease_until and rows
        assert all(r[3] > run.lease_until for r in rows)
        assert launch.ledger() == launch.before
        before = run
    if hook is None:
        assert (PID, signal.SIGTERM) in job.group.sent
    else:
        assert job.stops == [(job.grant, HANDLE)]
    job.group.alive = False
    done, rows = _watch(launch, store, job, settled=1)
    assert done.state == "failed" and done.reserved is None and not rows
    assert done.handle == HANDLE and not done.handle_open
    assert done.data["swept_tag"] == (
        "wall-timeout" if reason == "deadline" else "killed-by-operator"
    )
    _check(c, job.grant.holder, (launch.peer.id, CODE))
    assert job.seen.released == [job.grant]


@pytest.mark.parametrize("request_kind", ["operator", "deadline", "cancel"])
def test_a_changed_identity_alone_cannot_refund_a_live_group(
    launch, store, monkeypatch, request_kind
):
    """A changed identity never authorizes a signal, and it can be a ps string."""
    job = _cancelling(launch, monkeypatch, request=request_kind)
    monkeypatch.setattr(
        ssh_node, "_detached_identity_reason", lambda _: "start-time-mismatch"
    )
    for _ in range(2):
        run, rows = _watch(launch, store, job)
        assert run.child_outstanding and run.reserved == job.reserved
        assert rows and launch.ledger() == launch.before
        assert job.seen.released == []
        assert not any(sig for _, sig in job.group.sent)
    job.group.alive = False
    done, rows = _watch(launch, store, job, settled=1)
    assert done.state == ("cancelled" if request_kind == "cancel" else "failed")
    assert done.reserved is None and not rows and job.seen.released == [job.grant]


@pytest.mark.parametrize("request_kind", ["operator", "deadline"])
def test_tracked_stop_hook_runs_after_returning_the_pool_connection(
    launch, store, monkeypatch, request_kind
):
    """A stop hook can use the pool even when there is just one connection."""
    job = _cancelling(launch, monkeypatch, "returns", request=request_kind)
    original = store.pool.connection
    busy = 0

    @contextmanager
    def single_borrow(*args, **kwargs):
        nonlocal busy
        if busy:
            raise AssertionError("borrowed twice")
        busy += 1
        try:
            with original(*args, **kwargs) as conn:
                yield conn
        finally:
            busy -= 1

    monkeypatch.setattr(store.pool, "connection", single_borrow)
    _watch(launch, store, job)
    assert job.stops == [(job.grant, HANDLE)]


@pytest.mark.parametrize("reason", ["operator", "deadline"])
@pytest.mark.parametrize("gap", ["authority", "identity", "signal"])
def test_a_missed_escalation_is_retried_after_a_fresh_check(
    launch, store, monkeypatch, reason, gap
):
    """A transient delivery failure must not look like a delivered KILL."""
    job = _cancelling(launch, monkeypatch, request=reason)
    _watch(launch, store, job)
    assert (PID, signal.SIGTERM) in job.group.sent
    delivered: list[tuple[int, int]] = []

    def send(group, sig):
        if sig == signal.SIGKILL:
            if gap == "signal" and not delivered and blocked:
                raise PermissionError("transient test failure")
            delivered.append((group, sig))
        return job.group(group, sig)

    blocked = True
    monkeypatch.setattr("os.killpg", send)
    real = ssh_node._signal_tracked_stop

    def deliver(ctx, handle, spec, sig):
        assert sig == signal.SIGKILL
        with monkeypatch.context() as patch:
            if gap == "authority":
                patch.setattr(ssh_node, "_can_drive", lambda *_: False)
                patch.setattr(ssh_node, "_owns_dispatch", lambda *a, **kw: False)
            elif gap == "identity":
                patch.setattr(
                    ssh_node,
                    "_detached_identity_reason",
                    lambda _: "identity-unreadable",
                )
            return real(ctx, handle, spec, sig)

    with monkeypatch.context() as patch:
        patch.setattr(ssh_node, "_signal_tracked_stop", deliver)
        run, rows = _watch(launch, store, job)
        assert not delivered and run.child_outstanding and rows
    blocked = False
    for _ in range(2):
        run, rows = _watch(launch, store, job)
        assert rows and run.child_outstanding
    assert delivered == [(PID, signal.SIGKILL)]
    assert run.data["cancel_kill_at"]
    job.group.alive = False
    done, rows = _watch(launch, store, job, settled=1)
    assert not rows and done.state == "failed"


def test_a_transient_cancel_kill_failure_does_not_consume_the_signal(
    launch, store, monkeypatch
):
    """Stop delivery is actionable again once the signal can reach the child."""
    job = _cancelling(launch, monkeypatch, deny=(signal.SIGKILL,))
    _held(launch, job, *_watch(launch, store, job))
    _held(launch, job, *_watch(launch, store, job))
    assert [sig for _, sig in job.group.sent if sig] == [signal.SIGTERM, signal.SIGKILL]
    job.group.deny.clear()
    for _ in range(2):
        _held(launch, job, *_watch(launch, store, job))
    assert [sig for _, sig in job.group.sent if sig] == [
        signal.SIGTERM,
        signal.SIGKILL,
        signal.SIGKILL,
    ]
    assert _get(launch.c, job.n).data["cancel_kill_at"]
    job.group.alive = False
    _settled(launch, store, job)


@pytest.mark.parametrize("reason", ["operator", "deadline"])
def test_a_stop_revoked_in_the_delivery_window_sends_nothing_then_delivers_once(
    launch, store, monkeypatch, reason
):
    """Delivery re-reads the request. The pass-start snapshot cannot signal."""
    job = _cancelling(launch, monkeypatch, request=reason)
    # A long grace keeps KILL out, so a later pass could only repeat TERM.
    monkeypatch.setattr(ssh_node, "_CANCEL_KILL_GRACE_S", 3600.0)
    c = launch.c
    armed = _get(c, job.n)
    assert armed.lease_until is not None
    later = armed.lease_until + timedelta(hours=1)  # after any live lease
    real = ssh_node._signal_tracked_stop
    window: list[tuple] = []

    def revoke_then_deliver(ctx, handle, spec, sig):
        # The pass has chosen its signal and returned its connection.
        if reason == "operator":
            changed = jobrun.data_put(c, job.n, {"kill_requested": None})
        else:
            changed = jobrun.deadline(c, job.n, later)
        c.commit()
        window.append((claim_holds.captured(ctx.meta), handle, sig, changed))
        return real(ctx, handle, spec, sig)

    with monkeypatch.context() as patch:
        patch.setattr(ssh_node, "_signal_tracked_stop", revoke_then_deliver)
        run, rows = _watch(launch, store, job)
    assert window == [(job.grant, HANDLE, signal.SIGTERM, True)]
    assert not any(sig for _, sig in job.group.sent), "a revoked stop was sent"
    assert "cancel_term_at" not in run.data and "cancel_kill_at" not in run.data
    assert run.state == "running" and run.claim == job.grant
    assert run.child_outstanding and run.handle_open
    assert run.reserved == job.reserved and rows and job.seen.released == []
    assert launch.ledger() == launch.before
    # Put the same stop back. The next pass then takes the stop path again.
    if reason == "operator":
        assert "kill_requested" not in run.data
        assert jobrun.data_put(c, job.n, {"kill_requested": True})
    else:
        assert run.deadline == later
        assert jobrun.deadline(c, job.n, PAST, job.grant)
    for _ in range(3):  # the delivery, then two passes that must not repeat it
        run, rows = _watch(launch, store, job)
        assert run.state == "running" and run.child_outstanding and rows
    assert [sig for _, sig in job.group.sent if sig] == [signal.SIGTERM]
    assert run.data["cancel_term_at"] and "cancel_kill_at" not in run.data
    assert launch.ledger() == launch.before and job.seen.released == []
    job.group.alive = False
    done, rows = _watch(launch, store, job, settled=1)
    assert done.state == "failed" and done.reserved is None and not rows
    assert done.data["swept_tag"] == (
        "wall-timeout" if reason == "deadline" else "killed-by-operator"
    )
    assert job.seen.released == [job.grant]
    _check(c, job.grant.holder, (launch.peer.id, CODE))


@pytest.mark.parametrize("withdrawn", [True, False], ids=["withdrawn", "standing"])
def test_a_kill_withdrawn_before_the_grant_check_cannot_label_a_natural_exit(
    launch, store, monkeypatch, withdrawn
):
    """A kill the operator took back cannot label the child's own exit."""
    job = _cancelling(launch, monkeypatch, request="operator")
    c = launch.c
    real = ssh_node._kill_and_terminalize
    window: list[tuple] = []
    polls: list[tuple] = []

    def exit_in_the_window(ctx, handle, spec, **how):
        # The pass holds its snapshot. The kill path has not checked its grant yet.
        changed = False
        if withdrawn:
            # A row lock held across this call fails the test instead of hanging it.
            c.execute("SET LOCAL lock_timeout = '5s'")
            changed = jobrun.data_put(c, job.n, {"kill_requested": None})
            c.commit()
        job.group.alive = False  # the child exits by itself and nothing signalled it
        grant = claim_holds.captured(ctx.meta)
        window.append((grant, handle, how["swept_tag"], changed))
        return real(ctx, handle, spec, **how)

    with monkeypatch.context() as patch:
        patch.setattr(ssh_node, "_kill_and_terminalize", exit_in_the_window)
        c.commit()  # the pass uses pool connections and skips locked rows
        counts = ssh_node._watch_in_flight(store, HOST)
    run, rows = _get(c, job.n), _debit(c, job)
    assert window == [(job.grant, HANDLE, "killed-by-operator", withdrawn)]
    assert not any(sig for _, sig in job.group.sent), "a natural exit was signalled"
    if not withdrawn:  # control. A standing request still owns the verified exit.
        assert counts == (1, 0) and run.state == "failed"
        assert run.data["swept_tag"] == "killed-by-operator"
        assert run.reserved is None and not rows and not run.handle_open
        assert job.seen.released == [job.grant]
        _check(c, job.grant.holder, (launch.peer.id, CODE))
        return
    assert run.data.get("swept_tag") != "killed-by-operator", (
        "a withdrawn kill was recorded as killed-by-operator"
    )
    assert counts == (0, 0), f"the withdrawn pass returned {counts} at {run.state}"
    assert run.state == "running" and run.finished_at is None
    assert run.claim == job.grant and run.reserved == job.reserved
    assert run.handle == HANDLE and run.handle_open and run.child_outstanding
    assert [r[0] for r in rows] == sorted(job.reserved["hold_ids"])
    assert launch.ledger() == launch.before, "the debit moved before a normal poll"
    assert job.seen.released == [] and jobrun.owns(c, job.n, job.grant)
    stamps = {"kill_requested", "swept_tag", "cancel_term_at", "cancel_kill_at"}
    assert not stamps & set(run.data)

    def poll(ctx, handle):
        # The next ordinary poll sees the exit and settles under the same grant.
        grant = claim_holds.captured(ctx.meta)
        assert grant is not None
        closed = jobrun.handle_close(c, job.n)
        ended = state_runs.finish(c, job.n, grant, "succeeded")
        c.commit()
        polls.append((grant, handle, closed, ended is not None))
        return ended is not None

    job.seen.spec.poll = poll
    done, rows = _watch(launch, store, job, settled=1)
    assert polls == [(job.grant, HANDLE, True, True)]
    assert done.state == "succeeded" and done.reserved is None and not rows
    assert done.handle == HANDLE and not done.handle_open
    assert not done.child_outstanding and "swept_tag" not in done.data
    for _ in range(2):  # the coding debit would expose a second refund
        _check(c, job.grant.holder, (launch.peer.id, CODE))
        again, _ = _watch(launch, store, job)
        assert (again.state, again.reserved) == ("succeeded", None)
    assert len(polls) == 1
    _check(c, job.grant.holder, (launch.peer.id, CODE))
