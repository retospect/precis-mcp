"""A structured claim's detached launch spends the claim's own debit, once.

Pass the captured grant and the committed intent to the launcher. Inspect
accounting on a second connection during Popen. No child ever executes.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from precis import jobrun
from precis.workers import admission, claim_holds, state_runs
from precis.workers.admission import Footprint
from precis.workers.executors import ssh_node
from tests import test_claim_detached as detached
from tests import test_claim_hold_transfer as transfer
from tests import test_claim_launch_hold_protection as protection
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CODE, HOST, _check, _queue

job_store_connection = transfer.job_store_connection
node = transfer.node

# Fits twice beside the coding peer, so a raw second admission would succeed
# and show up as a child or a ledger change instead of a capacity refusal.
CHILD = Footprint(cpu_milli=1000, mem_mb=2048)
PID = 4321
NEWER = "2" * 32


def _ledger(store):
    """Committed hold rows and free counters, read on a pool connection."""
    with store.pool.connection() as conn:
        holds = conn.execute(
            "SELECT id, resource, units, expires_at > clock_timestamp() "
            "FROM resource_slot_holds WHERE host = %s ORDER BY id",
            (HOST,),
        ).fetchall()
        free = conn.execute(
            "SELECT resource, free FROM resource_slots "
            "WHERE host = %s ORDER BY resource",
            (HOST,),
        ).fetchall()
    return holds, free


class _Popen:
    """Recording seam. Samples the committed ledger at every creation attempt."""

    def __init__(self, probe, error=None):
        self.probe, self.error, self.seen = probe, error, []

    def __call__(self, argv, **kwargs):
        self.seen.append(self.probe())
        if self.error is not None:
            raise self.error
        return SimpleNamespace(pid=PID, wait=lambda timeout=None: 0)


def _babysit_done():
    """Let any launcher thread observe the fake exit before the ledger is read."""
    for thread in threading.enumerate():
        if thread.name.startswith("admission-babysit-"):
            thread.join(10)
            assert not thread.is_alive()


@pytest.fixture
def launch(node, store, tmp_path):
    """One worker identity with live coding work and a claimed chunk at intent."""
    c, holder = node
    peer = protection._coding(node)
    run = protection._launch(node, "intent", CHILD)
    _check(c, holder, (peer.id, CODE), (run.id, CHILD))  # one debit per claim
    meta = ssh_node._run_meta(_get(c, run.id))
    c.commit()
    assert claim_holds.captured(meta) is not None, "fixture lost the grant"
    assert {key: meta.get(key) for key in protection.INTENT} == protection.INTENT

    def ledger():
        return _ledger(store)

    def spawn(
        popen, *, meta=meta, job_id=run.id, footprint=CHILD, host=HOST, omit=False
    ):
        return admission.spawn(
            store,
            host,
            footprint,
            f"{HOST}:node",
            ["true"],
            log_path=tmp_path / "child.log",
            exit_file=tmp_path / "child.exit",
            popen=popen,
            job_id=job_id,
            **({} if omit else {"dispatch_meta": meta}),
        )

    return SimpleNamespace(
        c=c,
        run=run,
        peer=peer,
        meta=meta,
        spawn=spawn,
        ledger=ledger,
        popen=_Popen(ledger),
        before=ledger(),
    )


def _refused(launch, **changed):
    before = launch.ledger()
    with pytest.raises(admission.Refused):
        launch.spawn(launch.popen, **changed)
    assert launch.popen.seen == [], "a refused launch created a child"
    assert launch.ledger() == before, "a refused launch moved the ledger"


def test_structured_launch_spends_only_the_claims_debit(launch):
    """A launch adds no debit at Popen, refunds nothing on exit and leaves the grant current."""
    assert launch.spawn(launch.popen) == PID
    assert launch.popen.seen == [launch.before]  # one child, no second debit
    _babysit_done()
    assert launch.ledger() == launch.before  # child exit refunds nothing
    grant = claim_holds.captured(launch.meta)
    assert grant is not None
    assert claim_holds.current(launch.c, launch.run.id, grant)
    launch.c.commit()


def test_popen_failure_leaves_the_refund_to_claim_settlement(launch):
    """A launch error propagates without another debit or an early refund."""
    popen = _Popen(launch.ledger, OSError("exec format error"))
    with pytest.raises(OSError, match="exec format error"):
        launch.spawn(popen)
    _babysit_done()
    assert popen.seen == [launch.before]  # no transient debit at the attempt
    assert launch.ledger() == launch.before  # and no refund by the launcher


def test_one_intent_creates_one_child(launch):
    """Neither original nor refreshed metadata permits a second launch."""
    assert launch.spawn(launch.popen) == PID
    reread = ssh_node._run_meta(_get(launch.c, launch.run.id))
    launch.c.commit()
    for meta in (launch.meta, reread):
        with pytest.raises(admission.Refused):
            launch.spawn(launch.popen, meta=meta)
    _babysit_done()
    assert launch.popen.seen == [launch.before]
    assert launch.ledger() == launch.before


# Edit in place so the captured grant survives these individual field changes.
INTENT_FAULTS = {
    "attempt_missing": lambda meta, c, n: meta.pop("submit_attempt"),
    "attempt_empty": lambda meta, c, n: meta.update(submit_attempt=""),
    "attempt_other": lambda meta, c, n: meta.update(submit_attempt=NEWER),
    "host_missing": lambda meta, c, n: meta.pop("submit_host"),
    "host_other": lambda meta, c, n: meta.update(submit_host="elsewhere"),
    "started_missing": lambda meta, c, n: meta.pop("submit_started_at"),
    "row_moved_on": lambda meta, c, n: jobrun.data_put(c, n, {"submit_attempt": NEWER}),
}


@pytest.mark.parametrize("fault", list(INTENT_FAULTS))
def test_missing_or_stale_intent_creates_no_child(launch, fault):
    """Every submit intent field must be present and current before a child starts."""
    INTENT_FAULTS[fault](launch.meta, launch.c, launch.run.id)
    launch.c.commit()
    assert claim_holds.captured(launch.meta) is not None
    _refused(launch)


@pytest.mark.parametrize(
    "fault", ["boot_replaced", "other_run", "budget_expired", "demand_over_grant"]
)
def test_stale_claim_or_short_budget_creates_no_child(launch, monkeypatch, fault):
    """Launch requires the current boot, run, live lease and sufficient grant."""
    changed: dict[str, object] = {}
    if fault == "boot_replaced":
        transfer._restart(launch.c, monkeypatch)
    elif fault == "other_run":
        changed["job_id"] = launch.peer.id
    elif fault == "budget_expired":
        protection._expire(launch.c, launch.run)
    else:
        changed["footprint"] = replace(CHILD, mem_mb=CHILD.mem_mb + 1)
    _refused(launch, **changed)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "copy",
        "off_host",
        "empty",
        "wrong_host",
        "gpu",
        "account",
        "cancelled",
    ],
)
def test_claimed_job_cannot_default_to_a_second_admission(launch, case):
    """Mismatched metadata, a changed host or demand, and cancellation prevent launch."""
    if case == "cancelled":
        assert jobrun.cancel(launch.c, launch.run.id) == "cancel_requested"
        launch.c.commit()
    changes: dict[str, dict[str, object]] = {
        "missing": {"omit": True},
        "copy": {"meta": dict(launch.meta)},
        "off_host": {"footprint": replace(CHILD, off_host=True)},
        "empty": {"footprint": Footprint()},
        "gpu": {"footprint": replace(CHILD, gpu=1)},
        "account": {"footprint": replace(CHILD, account={"account:synthetic": 1})},
        "wrong_host": {"host": "another-node"},
        "cancelled": {},
    }
    _refused(launch, **changes[case])


def test_simultaneous_spawns_share_one_intent(launch):
    """Two concurrent spawns on one intent yield one child and one refusal with the ledger unchanged."""
    barrier = threading.Barrier(2)

    def attempt():
        barrier.wait(timeout=10)
        try:
            return launch.spawn(launch.popen)
        except admission.Refused:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt) for _ in range(2)]
        values = [f.result(timeout=15) for f in results]
    assert values.count(PID) == 1 and values.count(None) == 1
    _babysit_done()
    assert launch.popen.seen == [launch.before]
    assert launch.ledger() == launch.before


@pytest.mark.parametrize("created", [True, False], ids=["after_child", "before_child"])
def test_failed_submit_is_refunded_only_when_no_child_was_created(
    node, store, tmp_path, monkeypatch, created
):
    """Drive the real pass over a fresh chunk beside the live coding peer.

    A submit that raises once the child exists leaves no handle to poll or stop,
    so the run keeps its claim, intent and debit until its exit is confirmed.
    A Popen error creates no child and ordinary settlement fails and refunds.
    """
    c, holder = node
    monkeypatch.setenv("PRECIS_NODE", HOST)  # the pass claims as this node
    signalled: list[tuple[int, int]] = []

    def killpg(pgid, sig):  # the fake pid names no process of ours
        signalled.append((pgid, sig))
        raise PermissionError(pgid)

    monkeypatch.setattr("os.killpg", killpg)
    peer = protection._coding(node)
    number = _queue(c, "simulation", asdict(CHILD))
    c.commit()
    idle = _ledger(store)  # the coding debit alone
    error = None if created else OSError("exec format error")
    popen = _Popen(lambda: _ledger(store), error)
    plugin = detached._plugin(monkeypatch)
    intents: list[dict[str, object]] = []

    def submit(ctx, spec):
        intents.append({key: ctx.meta.get(key) for key in protection.INTENT})
        pid = admission.spawn(
            ctx.store,
            HOST,
            CHILD,
            f"{HOST}:node",
            ["true"],
            log_path=tmp_path / "child.log",
            exit_file=tmp_path / "child.exit",
            popen=popen,
            job_id=ctx.ref_id,
            dispatch_meta=ctx.meta,
        )
        raise RuntimeError(f"child {pid} is running and its handle was lost")

    plugin.spec.submit = submit

    def tick():
        c.commit()  # the pass works on pool connections
        counts = ssh_node.run_ssh_node_pass(store)
        _babysit_done()
        return counts

    def intent(run):
        return {key: (run.data or {}).get(key) for key in protection.INTENT}

    first = tick()
    assert first["claimed"] == 1 and len(intents) == 1, "the pass never submitted"
    assert len(popen.seen) == 1, "the launcher refused before Popen"
    charged = popen.seen[0]  # committed ledger at the one creation attempt
    need = CHILD.requirements()
    free = dict(idle[1])
    assert len(charged[0]) == len(idle[0]) + len(need)  # only the claim's rows
    assert dict(charged[1]) == {k: n - need.get(k, 0) for k, n in free.items()}
    if created:
        run = _get(c, number)
        assert run.state == "running" and run.launch_outstanding
        assert intent(run) == intents[0]
        _check(c, holder, (peer.id, CODE), (number, CHILD))
        tick()  # the next pass has no handle to poll and no proof of exit
        assert protection._sweep(c, store) == 0
        _check(c, holder, (peer.id, CODE), (number, CHILD))
        transfer._restart(c, monkeypatch)  # then the worker returns as a new boot
        tick()
        assert protection._sweep(c, store) == 0
        kept = _get(c, number)
        assert kept.state == "running" and kept.launch_outstanding
        assert intent(kept) == intents[0] and kept.reserved == run.reserved
        assert popen.seen == [charged] and _ledger(store) == charged
        protection._settle(c, number)  # recovery. The operator confirmed the exit
    else:
        assert first == {"claimed": 1, "ok": 0, "failed": 1}
        done = _get(c, number)
        assert done.state == "failed" and done.reserved is None
        assert not done.launch_outstanding
        assert "exec format error" in (done.error or "")
        assert protection._holds(c, number) == []
    for _ in range(2):  # one refund only. The coding debit would expose a second
        assert tick()["claimed"] == 0
        assert protection._sweep(c, store) == 0
        assert popen.seen == [charged] and _ledger(store) == idle
        _check(c, holder, (peer.id, CODE))
    assert signalled == []
    c.commit()


@pytest.mark.parametrize("when", ["before_handle", "after_handle"])
@pytest.mark.parametrize("action", ["complete", "give_back", "park", "cancel", "close"])
def test_worker_cannot_refund_a_possibly_live_child(launch, when, action):
    """An outstanding launch blocks finish, yield, park and close without a refund."""
    c, n = launch.c, launch.run.id
    assert launch.spawn(launch.popen) == PID
    grant = launch.run.claim
    if when == "after_handle":
        assert ssh_node._persist_detached_handle(c, n, launch.meta, None, "running")
    if action == "cancel":
        assert state_runs.cancel(c, n) == "cancel_requested"
    c.commit()
    before = _get(c, n)
    if action in ("complete", "cancel"):
        status = "succeeded" if action == "complete" else "cancelled"
        assert state_runs.finish(c, n, grant, status) is None
    elif action == "give_back":
        assert not state_runs.give_back(c, n, grant)
    elif action == "park":
        assert not state_runs.park(c, n, grant, "waiting_time")
    else:
        assert state_runs.close(c, n, "failed") is None
    c.commit()
    assert _get(c, n) == before and launch.ledger() == launch.before
    if when == "after_handle":
        assert jobrun.handle_close(c, n)
        assert state_runs.finish(
            c, n, grant, "cancelled" if action == "cancel" else "succeeded"
        )
        c.commit()
    else:
        protection._settle(c, n)
    _check(c, grant.holder, (launch.peer.id, CODE))
