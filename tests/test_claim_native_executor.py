"""job_inproc fences dispatch and settlement with the exact claim generation.
One synthetic workload competes with the fixture chunk for one shared host budget."""

from dataclasses import asdict
from types import SimpleNamespace

import pytest

from precis import jobrun
from precis.workers import claim_holds, job_types, run_state, state_runs
from precis.workers.executors import _common, job_inproc
from tests import test_unified_worker_admission as cases
from tests.test_unified_worker_admission import CAP, CHUNK, CODE, HOST, _check

claim, gates = cases.claim, cases.gates
job_store_connection = cases.job_store_connection
node = cases.node
NAME = "synthetic_inproc_coding"
EXPIRE = (
    "UPDATE resource_slot_holds SET expires_at=now()-interval '1 second' WHERE id=%s"
)


@pytest.fixture
def plugin(node, monkeypatch):
    """A job_inproc spec whose dispatch runs no process, model or network call."""
    seen = SimpleNamespace(calls=[], raises=False, lose=None, renew=False, renewed=None)

    def dispatch(ctx, spec):
        seen.calls.append(claim_holds.captured(ctx.meta))
        if seen.lose is not None:  # a peer expires one hold while the plugin runs
            with ctx.store.pool.connection() as peer:
                peer.execute(EXPIRE, (seen.lose,))
                peer.commit()
            if seen.renew:
                seen.renewed = ctx.renew_lease()
        if seen.raises:
            raise RuntimeError("synthetic plugin error")
        ctx.result("job_result", text="synthetic")

    monkeypatch.setitem(
        job_types._PLUGIN_SPECS,
        NAME,
        job_types.JobTypeSpec(
            name=NAME,
            params_schema={"type": "object"},
            requires=frozenset(),
            compatible_executors=frozenset({"job_inproc"}),
            description="Synthetic in-process workload",
            dispatch=dispatch,
        ),
    )
    return seen


def _claim(c, store, n):
    assert _common.reserve_host() == HOST
    rows = _common.claim_executor_jobs(
        c,
        executor="job_inproc",
        limit=1,
        node=HOST,
        reserve_host_id=HOST,
        reclaim_stale_running=True,
        check_job_type_requires=True,
        include_job_types=(NAME,),
    )
    assert [row[0] for row in rows] == [n]
    c.commit()
    return job_inproc._build_dispatch_context(
        store, *rows[0], lease_seconds=job_inproc._lease_seconds()
    )


def _run(ctx):
    """Drive one captured generation through the pass's normal settlement."""
    try:
        return job_inproc._run_one(ctx) == "ok"
    except Exception as exc:
        job_inproc._settle_uncaught(ctx.store, ctx.ref_id, ctx.meta, exc)
        return False


def _pair(node, store):
    """Take generation one, give it back, then take generation two on one worker."""
    c, holder = node
    n, created = jobrun.put(
        c,
        NAME,
        "job_inproc",
        "writer",
        params={},
        due_at=claim.PAST,
        data={"footprint_req": asdict(CODE)},
        thing=True,
    )
    sim = cases._queue(c, "simulation", asdict(CHUNK))
    old = _claim(c, store, n)
    one = claim_holds.captured(old.meta)
    assert created and one == jobrun.Claim(n, holder, 1) == run_state.proof(one)
    _check(c, holder, (n, CODE))
    assert state_runs.give_back(c, n, one, due_at=claim.PAST)
    c.commit()
    _check(c, holder)
    new = _claim(c, store, n)
    two = claim_holds.captured(new.meta)
    assert two == jobrun.Claim(n, holder, 2) == run_state.proof(two)
    assert claim_holds.current(c, n, two) and not claim_holds.current(c, n, one)
    c.commit()
    _check(c, holder, (n, CODE))  # one reservation at launch, never two
    assert cases._take(c, "simulation") == []  # the shared budget stays debited
    c.rollback()
    return n, sim, old, new


def _arrange(c, n, plugin, case):
    if case == "cancel":
        assert state_runs.cancel(c, n) == "cancel_requested"
        c.commit()
    plugin.raises = case == "raise"


def _snap(c, n):
    """Committed run row, events, results, hold rows and free counters."""
    run = claim._get(c, n)
    reads = (
        ("SELECT event, payload FROM core.event WHERE run=%s ORDER BY id", n),
        (
            "SELECT id FROM core.record WHERE type='job_result' AND root=%s ORDER BY id",
            run.record,
        ),
        (
            "SELECT id, resource, units FROM resource_slot_holds WHERE host=%s ORDER BY id",
            HOST,
        ),
    )
    rows = [c.execute(sql, (value,)).fetchall() for sql, value in reads]
    free = {k: gates._free(c, k) for k in CAP}
    c.commit()
    return run, *rows, free


def _settled(c, holder, n, sim, state):
    run = claim._get(c, n)
    assert run.state == state and run.reserved is None and run.lease_until is None
    _check(c, holder)  # every unit came back exactly once
    sim_grant = cases._one(c, "simulation", sim)  # the competitor now fits
    cases._end(c, sim, sim_grant)
    _check(c, holder)
    c.commit()


@pytest.mark.parametrize(
    "case,state", [("ok", "succeeded"), ("cancel", "cancelled"), ("raise", "failed")]
)
def test_current_generation_two_settles_once(node, store, plugin, case, state):
    """Success, cancellation and failure return the current grant's units exactly once."""
    c, holder = node
    n, sim, _, new = _pair(node, store)
    _arrange(c, n, plugin, case)
    assert _run(new) is (case != "raise")
    assert plugin.calls == (
        [] if case == "cancel" else [claim_holds.captured(new.meta)]
    )
    run, _, results, _, _ = _snap(c, n)
    assert len(results) == (case == "ok")
    assert ("synthetic plugin error" in (run.error or "")) == (case == "raise")
    _settled(c, holder, n, sim, state)


@pytest.mark.parametrize("case", ["ok", "cancel", "raise"])
def test_stale_generation_one_never_dispatches_or_writes(node, store, plugin, case):
    """A superseded first grant cannot call the plugin or change committed state."""
    c, _ = node
    n, _, old, new = _pair(node, store)
    _arrange(c, n, plugin, case)
    before = _snap(c, n)
    _run(old)
    assert plugin.calls == []
    assert _snap(c, n) == before  # no event, data, result, state or refund
    current_grant = claim_holds.captured(new.meta)
    assert current_grant is not None
    assert claim_holds.current(c, n, current_grant)
    c.commit()
    assert cases._take(c, "simulation") == []  # generation two still owns the budget


@pytest.mark.parametrize("renew", [True, False], ids=["renew_reports_loss", "silent"])
def test_loss_during_plugin_error_leaves_settlement_to_recovery(
    node, store, plugin, renew
):
    """Expiry during plugin failure leaves the run and its ledger unchanged."""
    c, _ = node
    n, _, _, new = _pair(node, store)
    plugin.lose = claim._get(c, n).reserved["hold_ids"][0]
    plugin.raises, plugin.renew = True, renew
    before = _snap(c, n)
    assert _run(new) is False
    assert len(plugin.calls) == 1 and plugin.renewed is (False if renew else None)
    assert _snap(c, n) == before  # a sweep or forced close settles the lost claim
    current_grant = claim_holds.captured(new.meta)
    assert current_grant is not None
    assert not claim_holds.current(c, n, current_grant)
    c.commit()


@pytest.mark.parametrize("reason", ["missing", "unknown", "absent"])
def test_bad_entry_only_fails_the_current_take(
    node, store, plugin, monkeypatch, reason
):
    """Invalid assignments should be settled without running a handler."""
    c, holder = node
    n, sim, old, new = _pair(node, store)
    for ctx in (old, new):
        if reason == "missing":
            ctx.meta.pop("job_type")
        elif reason == "unknown":
            ctx.meta["job_type"] = "missing_synthetic_handler"
        else:
            monkeypatch.setattr(
                job_inproc,
                "get_job_type",
                lambda name: SimpleNamespace(name=name, dispatch=None),
            )
    before = _snap(c, n)
    assert not _run(old)
    assert _snap(c, n) == before
    _run(new)
    assert not plugin.calls
    _settled(c, holder, n, sim, "failed")


@pytest.mark.parametrize("explicit", [True, False])
def test_success_without_the_last_hold_cannot_count_as_completed(
    node, store, plugin, monkeypatch, explicit
):
    """A refused terminal write is visible to the executor, even after normal return."""
    c, _ = node
    n, _, _, new = _pair(node, store)
    lost = claim._get(c, n).reserved["hold_ids"][0]
    calls = []

    def dispatch(ctx, spec):
        calls.append(ctx.ref_id)
        c.execute(EXPIRE, (lost,))
        c.commit()
        ctx.result("job_result", text="late")
        if explicit:
            ctx.set_status("succeeded")

    monkeypatch.setattr(
        job_inproc,
        "get_job_type",
        lambda name: SimpleNamespace(name=name, dispatch=dispatch),
    )
    before = _snap(c, n)
    assert not _run(new)
    assert calls == [n]
    assert _snap(c, n) == before
