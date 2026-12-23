"""Executor transitions and dispatch tools on runs with legacy jobs refused."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest

from precis import jobapi, jobrun, liveness
from precis.jobrun import Holder
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.utils import job_footprint
from precis.workers import claim_holds, job_types, run_state, sweep_runs
from precis.workers._mint import mint_background_job
from precis.workers.executors import _common as common
from precis.workers.executors import (
    coordinator,
    ssh_node,
)
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._dispatch import _build_dispatch_context
from precis.workers.executors._yield import Done, WakeWhen, Yield
from precis.workers.job_types import JobTypeSpec

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
HOLDER = Holder("host-a", "worker-test", "test-boot")
PAST = datetime(2000, 1, 1, tzinfo=UTC)
EXECUTORS = frozenset({"coordinator", "ssh_node"})

pytestmark = [
    pytest.mark.db,
    pytest.mark.usefixtures("job_run_enabled", "worker_setup", "no_legacy"),
]


def _forbid(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("legacy job path reached")


@pytest.fixture
def worker_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    monkeypatch.setattr(common, "reserve_host", lambda: HOLDER.host)
    monkeypatch.setenv("PRECIS_NODE", HOLDER.host)
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)
    monkeypatch.setenv("PRECIS_CLAIM_CLASS_RANK", "1")
    for executor in EXECUTORS:
        monkeypatch.setitem(common._bg_share_ticks, executor, 0)
    monkeypatch.setattr(common, "installed_job_types", lambda: ["swap-three"])
    monkeypatch.setattr(
        job_footprint, "take", lambda _: {"ru_maxrss_mb": None, "cpu_s": None}
    )


@pytest.fixture
def no_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common._footprint_admission, "predicted_rss_mb", _forbid)


def _spec(monkeypatch: pytest.MonkeyPatch, **values: Any) -> JobTypeSpec:
    # The type is compatible with every dispatch-protocol executor, so it
    # must name a protocol; a hook the test does not drive must not run.
    if "poll" in values and "submit" not in values:
        values["submit"] = _forbid
    if not {"run", "dispatch", "submit", "poll"} & values.keys():
        values["dispatch"] = _forbid
    spec = JobTypeSpec(
        name="swap-three",
        params_schema={"type": "object"},
        compatible_executors=EXECUTORS,
        requires=frozenset(),
        description="Test executor",
        **values,
    )
    monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)
    return spec


def _mint(
    store: Store, conn: psycopg.Connection[Any], executor: str, **values: Any
) -> jobrun.Run:
    run = mint_background_job(
        store,
        conn=conn,
        executor=executor,
        job_type=values.pop("job_type", "swap-three"),
        title="executor test",
        **values,
    )
    assert isinstance(run, jobrun.Run)
    return run


def _get(conn: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobapi.get(conn, number)
    assert run is not None
    return run


def _resources(store: Store) -> None:
    store.record_heartbeat(HOLDER.host)
    store.sync_host_resource_slots(HOLDER.host, {"gpu": 1})


def _assert_finished(
    store: Store, conn: psycopg.Connection[Any], number: int
) -> jobrun.Run:
    run = _get(conn, number)
    assert run.state == "succeeded"
    assert run.reserved is None
    assert run.started_at is not None and run.finished_at is not None
    assert store.resource_slots_for_host(HOLDER.host)[0].free == 1
    assert jobrun.history(conn, [number], names=["job.event"])
    assert store.count_refs(kind="job") == 0
    return run


@pytest.mark.parametrize("executor", ["coordinator", "ssh_node"])
def test_dispatch_pass_finishes_and_refunds(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    executor: str,
) -> None:
    conn = job_store_connection
    seen: list[int] = []

    def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> Done | None:
        seen.append(ctx.ref_id)
        assert ctx.meta["job_type"] == spec.name
        assert ctx.renew_lease is not None and ctx.renew_lease()
        ctx.append_chunk("job_event", "dispatcher ran")
        if executor == "coordinator":
            return Done("stub finished")
        ctx.set_status("succeeded")
        return None

    _spec(monkeypatch, dispatch=dispatch)
    _resources(store)
    run = _mint(store, conn, executor, meta_extra={"requires": {"gpu": 1}})
    conn.commit()
    execute = (
        coordinator.run_coordinator_pass
        if executor == "coordinator"
        else ssh_node.run_ssh_node_pass
    )
    assert execute(store, limit=1) == {"claimed": 1, "ok": 1, "failed": 0}
    assert seen == [run.id]
    _assert_finished(store, conn, run.id)


def test_children_yield_uses_wake_deadline_and_overdue_sweep(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    child = _mint(store, conn, "ssh_node")

    def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> Yield:
        return Yield(
            {"phase": "waiting"},
            WakeWhen("children_done", {"child_job_ids": [child.id]}),
        )

    _spec(monkeypatch, dispatch=dispatch)
    _resources(store)
    parent = _mint(store, conn, "coordinator", meta_extra={"requires": {"gpu": 1}})
    conn.commit()
    assert coordinator.run_coordinator_pass(store, limit=1) == {
        "claimed": 1,
        "ok": 1,
        "failed": 0,
    }
    parked = _get(conn, parent.id)
    assert parked.state == "waiting_children"
    assert parked.wake["payload"]["child_job_ids"] == [child.id]
    assert parked.wake["deadline"] > datetime.now(UTC).timestamp()
    assert "wake_deadline" not in parked.data
    assert parked.data["coordinator_state"] == {"phase": "waiting"}
    assert parked.claimed_by is None and parked.lease_until is None
    assert parked.reserved is None
    assert store.resource_slots_for_host(HOLDER.host)[0].free == 1
    assert (
        sweep_runs.wake_due(conn, now=datetime.now(UTC) + timedelta(days=1), limit=10)
        == []
    )
    assert (
        sweep_runs.wake_children_overdue(
            conn, now=datetime.fromtimestamp(parked.wake["deadline"] - 1, UTC), limit=10
        )
        == []
    )
    changed = sweep_runs.wake_children_overdue(
        conn, now=datetime.fromtimestamp(parked.wake["deadline"] + 1, UTC), limit=10
    )
    assert [run.id for run in changed] == [parent.id]
    assert _get(conn, parent.id).state == "queued"
    assert _get(conn, child.id).state == "queued"


def _detached(store: Store, conn: psycopg.Connection[Any], handle: Any) -> jobrun.Run:
    run = _mint(store, conn, "ssh_node", params={"target_node": HOLDER.host})
    taken = jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    assert taken is not None
    assert ssh_node._persist_detached_handle(
        conn, run.id, claim_holds.metadata(taken), None, handle
    )
    conn.commit()
    return taken


def test_detached_handle_poll_renews_and_reaps_with_close(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    handle = {
        "pid": 1234,
        "pgid": 1234,
        "boot_id": "compute-boot",
        "proc_start_time": 5,
    }
    polled: list[int] = []
    killed: list[Any] = []
    reaped: list[Any] = []

    def poll(ctx: DispatchContext, actual: Any) -> bool:
        assert actual == handle
        polled.append(ctx.ref_id)
        if len(polled) == 1:
            return False
        ctx.set_status("succeeded")
        return True

    _spec(
        monkeypatch,
        poll=poll,
        kill=lambda ctx, actual: killed.append(actual),
        reap=lambda ctx, actual: reaped.append(actual),
    )
    recorded = Mock(wraps=jobrun.handle_set)
    monkeypatch.setattr(jobrun, "handle_set", recorded)
    run = _detached(store, conn, handle)
    recorded.assert_called_once()
    assert recorded.call_args.args[1:] == (run.id, run.claim, handle)
    monkeypatch.setattr(ssh_node, "_handle_log_mtime", lambda _: PAST)
    assert ssh_node.run_ssh_node_pass(store, limit=1) == {
        "claimed": 0,
        "ok": 0,
        "failed": 0,
    }
    active = _get(conn, run.id)
    assert active.state == "running" and active.handle == handle and active.handle_open
    assert active.data["log_fresh_at"] == PAST.isoformat()
    assert active.lease_until is not None
    assert ssh_node.run_ssh_node_pass(store, limit=1) == {
        "claimed": 0,
        "ok": 1,
        "failed": 0,
    }
    fixtures.seed_run_fields(conn, run.id, finished_at=PAST)
    conn.commit()
    monkeypatch.setattr(ssh_node, "_detached_identity_reason", lambda _: None)
    monkeypatch.setattr(ssh_node, "_detached_group_alive", lambda _: True)
    assert ssh_node._reap_detached_orphans(store, HOLDER.host) == 1
    assert reaped == [handle]
    assert killed == [handle]
    closed = _get(conn, run.id)
    assert closed.state == "succeeded" and not closed.handle_open
    assert closed.handle == handle
    assert closed.data["detached_orphan_reaped"]["action"] == "killed"
    assert ssh_node._reap_detached_orphans(store, HOLDER.host) == 0


def test_cancel_running_detached_job_closes_handle(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    handle = {
        "pid": 1234,
        "pgid": 1234,
        "boot_id": "compute-boot",
        "proc_start_time": 5,
    }
    killed: list[Any] = []
    _spec(monkeypatch, poll=_forbid, kill=lambda ctx, actual: killed.append(actual))
    run = _detached(store, conn, handle)
    assert jobrun.cancel(conn, run.id) == "cancel_requested"
    conn.commit()
    monkeypatch.setattr(ssh_node, "_detached_identity_reason", lambda _: None)
    monkeypatch.setattr(ssh_node, "_detached_group_alive", lambda _: True)
    ssh_node.run_ssh_node_pass(store, limit=1)
    assert killed == [handle]
    assert _get(conn, run.id).state == "cancel_requested"
    assert _get(conn, run.id).data["cancel_term_at"]
    monkeypatch.setattr(ssh_node, "_detached_group_alive", lambda _: False)
    ssh_node.run_ssh_node_pass(store, limit=1)
    cancelled = _get(conn, run.id)
    assert cancelled.state == "cancelled" and not cancelled.handle_open
    assert jobrun.history(conn, [run.id], names=["job.event"])


def test_orphan_skipped_cleanup_stamp_closes_handle(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    _spec(monkeypatch, kill=_forbid, reap=_forbid)
    run = _detached(
        store,
        conn,
        {"pid": 1234, "pgid": 1234, "boot_id": "compute-boot", "proc_start_time": 5},
    )
    assert run_state.finish(store, run.id, "succeeded", conn=conn, grant=run.claim)
    fixtures.seed_run_fields(conn, run.id, finished_at=PAST)
    conn.commit()
    monkeypatch.setattr(
        ssh_node, "_detached_identity_reason", lambda _: "boot-mismatch"
    )
    assert ssh_node._reap_detached_orphans(store, HOLDER.host) == 1
    skipped = _get(conn, run.id)
    assert skipped.data["detached_orphan_skipped"]["reason"] == "boot-mismatch"
    assert not skipped.handle_open
    assert ssh_node._reap_detached_orphans(store, HOLDER.host) == 0


@pytest.mark.parametrize("owns_run", [False, True])
def test_ssh_submit_stamps_deadline(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    owns_run: bool,
) -> None:
    conn = job_store_connection
    handle = {"not_before": "later"}
    submit = Mock(return_value=handle)
    _spec(monkeypatch, submit=submit, poll=_forbid)
    run = _mint(
        store,
        conn,
        "ssh_node",
        params={"resources": {"wall_seconds": 120}},
    )
    taken = jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    assert taken is not None
    conn.commit()
    ctx = _build_dispatch_context(store, run.id, "test", claim_holds.metadata(taken))
    dropped = Mock()
    monkeypatch.setattr(ssh_node, "_drop_gone_job", dropped)
    if not owns_run:
        monkeypatch.setattr(
            run_state,
            "_holder",
            lambda: Holder(HOLDER.host, HOLDER.process, "stale-boot"),
        )
    monkeypatch.setattr(ssh_node.time, "time", lambda: PAST.timestamp())
    assert not ssh_node._run_one(ctx)
    assert submit.call_count == int(owns_run)
    launched = _get(conn, run.id)
    expected = PAST + timedelta(seconds=120 + ssh_node._LEASE_MARGIN_S)
    assert launched.deadline == (expected if owns_run else None)
    if owns_run:
        assert launched.handle == handle and launched.handle_open
    else:
        assert launched.handle is None and not launched.handle_open
    dropped.assert_not_called()
    assert "deadline" not in (launched.data or {})


@pytest.mark.parametrize("owns_run", [False, True])
@pytest.mark.parametrize("following", [False, True])
def test_ssh_cancel_follow_stamps_missing_deadline(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    owns_run: bool,
    following: bool,
) -> None:
    conn = job_store_connection
    poll = Mock(return_value=False)
    spec = _spec(monkeypatch, poll=poll)
    run = _mint(
        store,
        conn,
        "ssh_node",
        params={"resources": {"wall_seconds": 120}},
    )
    assert jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    assert jobrun.cancel(conn, run.id) == "cancel_requested"
    if following:
        assert jobrun.data_put(conn, run.id, {"cancel_follow": "missing-identity"})
    conn.commit()
    ctx = _build_dispatch_context(
        store, run.id, "test", ssh_node._run_meta(_get(conn, run.id))
    )
    if not owns_run:
        monkeypatch.setattr(
            run_state,
            "_holder",
            lambda: Holder(HOLDER.host, HOLDER.process, "stale-boot"),
        )
    monkeypatch.setattr(ssh_node.time, "time", lambda: PAST.timestamp())
    assert not ssh_node._cancel_unverifiable(ctx, spec, {}, "missing-identity")
    followed = _get(conn, run.id)
    assert followed.state == "cancel_requested"
    expected = PAST + timedelta(seconds=120 + ssh_node._LEASE_MARGIN_S)
    assert followed.deadline == (expected if owns_run else None)
    assert "deadline" not in (followed.data or {})
    assert poll.call_count == int(owns_run)
