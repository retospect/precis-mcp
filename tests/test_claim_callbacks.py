"""An old plugin callback has no authority over a second dispatch."""

from dataclasses import asdict

import pytest

from precis import jobrun
from precis.workers import claim_holds, state_runs
from precis.workers.executors import _common, ssh_node
from precis.workers.executors._dispatch import (
    _build_dispatch_context,
    _finalize_plugin_dispatch,
)
from tests import test_unified_worker_admission as cases
from tests.test_claim_hold_transfer import _rows
from tests.test_jobrun_claim import _get
from tests.test_unified_worker_admission import CODE, HOST, _check, _queue

job_store_connection = cases.job_store_connection
node = cases.node


def _dispatch(c, store, n):
    name, executor = cases.ROLES["coding"]
    rows = _common.claim_executor_jobs(
        c,
        executor=executor,
        limit=1,
        node=HOST,
        reserve_host_id=HOST,
        check_job_type_requires=True,
        reclaim_stale_running=True,
        include_job_types=(name,),
    )
    assert [r[0] for r in rows] == [n]
    c.commit()
    return _build_dispatch_context(store, *rows[0])


@pytest.mark.parametrize("mode", ["owned", "borrowed", "outer"])
def test_parent_failure_rolls_back_settlement_and_the_original_holds(
    node, store, monkeypatch, mode
):
    """Failure, evidence and refund belong to the same transaction."""
    c, holder = node
    n = _queue(c, "coding", asdict(CODE))
    grant = cases._one(c, "coding", n)
    before = _snapshot(c, n)
    c.commit()

    def fail_parent(_store, number, *, conn):
        assert number == n
        inside = _get(conn, n)
        assert inside.state == "failed" and inside.reserved is None
        assert inside.data["failure_class"] == "infra"
        assert not cases._holds(conn, n)
        raise RuntimeError("parent refused")

    monkeypatch.setattr("precis.utils.job_bubble.bubble_job_failure", fail_parent)
    if mode == "outer":
        c.execute("SELECT 1")
    with pytest.raises(RuntimeError, match="parent refused"):
        _common.record_failure(
            store,
            n,
            "test failure",
            failure_class="infra",
            gripe_rollback=None,
            grant=grant,
            conn=None if mode == "owned" else c,
        )
    c.rollback()
    assert _snapshot(c, n) == before
    _check(c, holder, (n, CODE))


def _pair(node, store):
    c, holder = node
    n = _queue(c, "coding", asdict(CODE))
    old = _dispatch(c, store, n)
    first = _get(c, n)
    assert state_runs.give_back(c, n, first.claim)
    c.commit()
    new = _dispatch(c, store, n)
    latest = _get(c, n)
    assert first.claim_generation == 1 and latest.claim_generation == 2
    assert first.claimed_by == latest.claimed_by == holder
    assert set(first.reserved["hold_ids"]).isdisjoint(latest.reserved["hold_ids"])
    c.commit()
    return old, new


def _snapshot(c, n):
    run = _get(c, n)
    events = c.execute(
        "SELECT event,payload FROM core.event WHERE run=%s ORDER BY id", (n,)
    ).fetchall()
    results = c.execute(
        "SELECT id FROM core.record WHERE type='job_result' AND root=%s", (run.record,)
    ).fetchall()
    return run, events, results, _rows(c)


@pytest.mark.parametrize(
    "operation",
    [
        "metadata",
        "log",
        "release",
        "defer",
        "failure",
        "success",
        "renew",
        "content",
        "finalize",
    ],
)
def test_callback_cannot_spend_a_later_grant(node, store, operation):
    """Replacing the claim in old metadata cannot authorize a write after a retake."""
    c, holder = node
    old, new = _pair(node, store)
    n = old.ref_id
    before = _snapshot(c, n)
    c.commit()
    # User scratch data must not supply authority, even when it names a real grant.
    old.meta.update(claim_generation=2, claim=asdict(before[0].claim))
    if operation == "metadata":
        with pytest.raises(RuntimeError, match="lost"):
            old.set_meta(late=1)
    if operation == "log":
        with pytest.raises(RuntimeError, match="lost"):
            old.append_chunk("job_event", "late line")
    if operation == "content":
        with pytest.raises(RuntimeError, match="lost"):
            with old.content():
                pass
    if operation == "release":
        assert jobrun.handle_set(c, n, before[0].claim, "live")
        c.commit()
        before = _snapshot(c, n)
        c.commit()
        with pytest.raises(RuntimeError, match="lost"):
            old.set_meta(compute_handle_released=True)
    if operation == "defer":
        assert not old.defer(None, "late defer")
    if operation == "failure":
        old.record_failure("late failure", failure_class="infra", open_tag="late")
    if operation == "success":
        old.result("job_result", text="first")
        old.set_status("succeeded")
    if operation == "finalize":
        old.result("job_result", text="first")
        _finalize_plugin_dispatch(store, n, ctx=old)
    if operation == "renew":
        assert not old.renew_lease()
    assert _snapshot(c, n) == before
    _check(c, holder, (n, CODE))
    c.commit()
    assert new.renew_lease()


@pytest.mark.parametrize(
    "operation", ["finalize", "finish", "defer", "failure", "meta", "ssh-meta"]
)
def test_later_grant_can_still_write_and_refund_once(node, store, operation):
    """The new grant permits metadata updates and releases all holds at settlement."""
    c, holder = node
    old, new = _pair(node, store)
    n = new.ref_id
    if operation == "ssh-meta":
        meta = ssh_node._run_meta(_get(c, n))
        new = _build_dispatch_context(store, n, "synthetic", meta)
        c.commit()
    if operation in ("meta", "ssh-meta"):
        new.set_meta(compute_handle={"pid": 12}, deadline=2000000000, kept=True)
        other = _get(c, n)
        assert other.data["kept"] and other.handle == {"pid": 12} and other.handle_open
        assert other.deadline is not None
        assert other.deadline.timestamp() == 2000000000
        new.set_meta(compute_handle_released=True)
        assert not _get(c, n).handle_open
    if operation == "defer":
        assert new.defer(None, "valid pause")
        assert _get(c, n).state == "waiting_time"
    elif operation == "failure":
        new.record_failure("valid failure", failure_class="infra")
        assert _get(c, n).state == "failed"
    else:
        new.result("job_result", text="fresh")
        if operation == "finalize":
            _finalize_plugin_dispatch(store, n, ctx=new)
        else:
            new.set_status("succeeded")
        assert _get(c, n).state == "succeeded"
        assert len(_snapshot(c, n)[2]) == 1
    assert _get(c, n).reserved is None
    _check(c, holder)


@pytest.mark.parametrize("operation", ["renew", "meta", "success"])
def test_recycled_callback_after_partial_hold_loss_does_nothing(node, store, operation):
    """An expired hold blocks renewal, metadata changes and success."""
    c, holder = node
    n = _queue(c, "coding", asdict(CODE))
    ctx = _dispatch(c, store, n)
    c.execute(
        "UPDATE resource_slot_holds SET expires_at=now()-interval '1 second' WHERE id=%s",
        (_rows(c)[0][0],),
    )
    c.commit()
    before = _snapshot(c, n)
    if operation == "renew":
        assert not ctx.renew_lease()
    if operation == "meta":
        with pytest.raises(RuntimeError, match="lost"):
            ctx.set_meta(late=1)
    if operation == "success":
        ctx.set_status("succeeded")
    assert _snapshot(c, n) == before


def test_yield_records_only_the_current_slice_and_refunds_its_exact_holds(node, store):
    """A same-boot retake must finish its slice without accepting the old callback."""
    c, holder = node
    old, new = _pair(node, store)
    n = new.ref_id
    before = _snapshot(c, n)
    c.commit()
    assert _common.yield_claim(store, n, meta_updates={"slice": "late"}) == "running"
    assert (
        _common.yield_claim(
            store,
            n,
            grant=claim_holds.captured(old.meta),
            meta_updates={"slice": "late"},
        )
        == "running"
    )
    assert _snapshot(c, n) == before
    c.commit()
    assert (
        _common.yield_claim(
            store,
            n,
            grant=claim_holds.captured(new.meta),
            meta_updates={"slice": "current"},
        )
        is None
    )
    ended = _get(c, n)
    assert ended.state == "yielded" and ended.data["slice"] == "current"
    assert ended.lease_until is None and ended.reserved is None
    assert not _rows(c)
    _check(c, holder)
