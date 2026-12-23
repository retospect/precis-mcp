"""The worker pass must handle exceptions under the same grant as its plugin."""

from dataclasses import asdict, replace

import pytest

from precis.workers import state_runs
from precis.workers.executors import job_inproc
from tests import test_unified_worker_admission as cases
from tests.test_claim_callbacks import _snapshot
from tests.test_jobrun_claim import PAST, _get
from tests.test_unified_worker_admission import CODE, HOST, _check, _queue, _take

node = cases.node
job_store_connection = cases.job_store_connection


@pytest.mark.parametrize(
    "event",
    ["exception", "config", "park", "retaken", "lost", "failed_elsewhere", "renew"],
)
def test_worker_finishes_only_its_own_callback(node, store, monkeypatch, event):
    """A callback error fails its run only while the original grant remains current."""
    c, owner = node
    monkeypatch.setenv("PRECIS_NODE", HOST)
    monkeypatch.setenv("PRECIS_JOB_INPROC_LEASE_S", "90")
    n = _queue(c, "coding", asdict(CODE))
    first = cases._one(c, "coding", n)
    assert state_runs.give_back(c, n, first)
    c.commit()
    observed = []
    notifications = []

    def dispatch(ctx, spec):
        current = _get(c, n)
        assert current.claim_generation == 2
        if event == "renew":
            assert ctx.renew_lease()
            left = c.execute(
                "SELECT extract(epoch from (lease_until-clock_timestamp())) FROM job.run WHERE id=%s",
                (n,),
            ).fetchone()
            observed.append(float(left[0]))
            return
        if event == "park":
            assert ctx.defer(None, "window")
        elif event == "lost":
            cases.fixtures.seed_run_fields(c, n, lease_until=PAST)
        elif event in ("retaken", "failed_elsewhere"):
            assert state_runs.give_back(c, n, current.claim)
            assert _take(c, "coding") == [n]
            if event == "failed_elsewhere":
                assert state_runs.finish(c, n, _get(c, n).claim, "failed")
        c.commit()
        observed.append(_snapshot(c, n))
        c.commit()
        if event not in ("failed_elsewhere", "lost"):
            raise RuntimeError("interrupted callback")

    original = job_inproc.get_job_type
    registered = original("synthetic_coding")
    assert registered is not None
    spec = replace(
        registered,
        dispatch=dispatch,
        on_failed=lambda ctx: notifications.append(ctx.ref_id),
    )
    monkeypatch.setattr(
        job_inproc,
        "get_job_type",
        lambda name: (
            original(name)
            if name != spec.name
            else (None if event == "config" else spec)
        ),
    )
    counts = job_inproc.run_job_inproc_pass(store)
    assert counts["claimed"] == 1
    row = _get(c, n)
    assert notifications == ([n] if event == "exception" else [])
    if event == "renew":
        assert len(observed) == 1 and 75 < observed[0] <= 90
        assert row.state == "succeeded"
    elif event in ("exception", "config"):
        assert row.state == "failed" and row.data["failure_class"] == "infra"
        assert counts["failed"] == 1 and counts["ok"] == 0
    else:
        assert observed == [_snapshot(c, n)]
        assert counts["ok"] == 0
    if event in ("lost", "retaken"):
        _check(c, owner, (n, CODE))
    else:
        _check(c, owner)
    if event == "park":
        assert row.state == "waiting_time"
    if event == "retaken":
        assert row.claim_generation == 3


@pytest.mark.parametrize("interrupt", ["_append_chunk", "_set_meta"])
def test_exception_settlement_rolls_back_if_evidence_fails(
    node, store, monkeypatch, interrupt
):
    """Observe the committed run from a separate connection after a failed write."""
    c, owner = node
    monkeypatch.setenv("PRECIS_NODE", HOST)
    n = _queue(c, "coding", asdict(CODE))
    c.commit()
    before, hit, notifications = [], [], []

    def dispatch(ctx, spec):
        before.append(_snapshot(c, n))
        c.commit()
        raise RuntimeError("interrupted callback")

    def lost(*args, **kwargs):
        hit.append(interrupt)
        raise RuntimeError("lost failure evidence")

    original = job_inproc.get_job_type
    registered = original("synthetic_coding")
    assert registered is not None
    spec = replace(
        registered,
        dispatch=dispatch,
        on_failed=lambda ctx: notifications.append(ctx.ref_id),
    )
    monkeypatch.setattr(
        job_inproc,
        "get_job_type",
        lambda name: spec if name == spec.name else original(name),
    )
    monkeypatch.setattr(job_inproc, interrupt, lost)
    counts = job_inproc.run_job_inproc_pass(store)
    assert counts == {"claimed": 1, "failed": 1, "ok": 0}
    assert hit == [interrupt]
    assert before == [_snapshot(c, n)]
    assert not notifications
    _check(c, owner, (n, CODE))


@pytest.mark.parametrize("event", ["expired", "retaken", "lost", "cancel", "copied"])
def test_worker_checks_again_at_the_start_of_the_next_handler(
    node, store, monkeypatch, event
):
    """A batch may sit behind earlier work while its own grant becomes invalid."""
    from tests.test_claim_callbacks import _dispatch

    c, holder = node
    n = _queue(c, "coding", asdict(CODE))
    ctx = _dispatch(c, store, n)
    current = _get(c, n)
    calls = []
    original = job_inproc.get_job_type("synthetic_coding")
    assert original is not None
    if event == "expired":
        cases.fixtures.seed_run_fields(c, n, lease_until=PAST)
    elif event == "lost":
        c.execute(
            "UPDATE resource_slot_holds SET expires_at=now()-interval '1 second' WHERE id=%s",
            (current.reserved["hold_ids"][0],),
        )
    elif event == "retaken":
        assert state_runs.give_back(c, n, current.claim)
        c.commit()
        _dispatch(c, store, n)
    elif event == "cancel":
        assert state_runs.cancel(c, n) == "cancel_requested"
    else:
        ctx = replace(ctx, meta=dict(ctx.meta))
    c.commit()
    fake = replace(original, dispatch=lambda *_: calls.append(n))
    monkeypatch.setattr(job_inproc, "get_job_type", lambda name: fake)
    before = _snapshot(c, n)
    c.commit()
    outcome = job_inproc._run_one(ctx)
    assert not calls
    if event == "cancel":
        assert outcome == "ok" and _get(c, n).state == "cancelled"
        _check(c, holder)
    else:
        assert outcome == "failed"
        assert _snapshot(c, n) == before
