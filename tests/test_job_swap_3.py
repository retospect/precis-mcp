"""Executor transitions and dispatch tools on runs with legacy jobs refused."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest

from precis import jobapi, jobrun, liveness, secrets
from precis.content import bind
from precis.jobrun import Holder
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.utils import job_footprint
from precis.workers import job_types, run_state, sweep_runs
from precis.workers._mint import mint_background_job
from precis.workers.executors import _common as common
from precis.workers.executors import (
    _sandbox_harvest,
    _sandbox_script,
    _sandbox_stage,
    claude_docker,
    claude_inproc,
    coordinator,
    devin_api,
    ssh_node,
)
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._yield import Done, WakeWhen, Yield
from precis.workers.job_types import JobTypeSpec

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
HOLDER = Holder("host-a", "worker-test", "test-boot")
PAST = datetime(2000, 1, 1, tzinfo=UTC)
EXECUTORS = frozenset({"coordinator", "devin_api", "ssh_node", "claude_docker"})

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
    monkeypatch.setattr(common, "worker_identity", liveness.worker_identity)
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
    monkeypatch.setattr(claude_docker, "_reconciled", True)
    monkeypatch.setattr(claude_docker, "_load_ok", lambda: True)
    monkeypatch.setattr(claude_docker, "_concurrency", lambda: 1)
    monkeypatch.setattr(claude_docker, "_STAGE_THREADS", {})
    monkeypatch.setenv("PRECIS_SANDBOX_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("PRECIS_DEVIN_ORG_ID", "test-org")
    monkeypatch.setattr(secrets, "get_secret", lambda _: "test-token")
    monkeypatch.setattr(ssh_node, "_run_tidy_hooks", lambda *_: None)


@pytest.fixture
def no_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    for module, names in (
        (
            ssh_node.jobrow_live,
            ("polling_jobs", "cancelling_jobs", "orphaned_detached_jobs"),
        ),
        (ssh_node.jobrow_held, ("adopted_submit_meta",)),
        (
            ssh_node.jobrow_keys,
            ("mark_detached_orphan_reaped", "mark_detached_orphan_skipped"),
        ),
        (
            ssh_node.jobrow_lease,
            (
                "stamp_lease",
                "stamp_coordinator_lease",
                "clear_lease",
                "renew_lease_if_mine",
                "renew_lease_with_log_freshness",
                "pin_to_submitting_node",
                "clear_failed_submit_attempt",
                "requeue_for_stage",
            ),
        ),
        (
            claude_docker.jobrow_live,
            ("running_sandboxes", "running_devin_jobs", "sandbox_stage_state"),
        ),
        (
            claude_docker.jobrow_held,
            ("job_status", "job_duration_seconds", "harvest_job_parent"),
        ),
        (claude_docker.jobrow_results, ("orphan_read_mcp_pid",)),
        (_sandbox_stage.jobrow_history, ("latest_stage_job",)),
    ):
        for name in names:
            monkeypatch.setattr(module, name, _forbid)
    for module in (ssh_node, claude_docker, devin_api):
        monkeypatch.setattr(module, "_poison_guard", _forbid)
    monkeypatch.setattr(common, "lane_seconds_in_window", _forbid)
    monkeypatch.setattr(common, "build_overlap_holds", _forbid)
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


def test_docker_pass_claims_polls_and_refunds(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    _spec(monkeypatch)
    _resources(store)
    run = _mint(
        store,
        conn,
        "claude_docker",
        params={"target_node": HOLDER.host},
        meta_extra={"requires": {"gpu": 1}},
    )
    conn.commit()
    launched: list[int] = []

    def launch(
        store: Store, number: int, meta: dict[str, Any], node: str | None
    ) -> bool:
        launched.append(number)
        assert node == HOLDER.host
        with store.tx() as active:
            assert _get(active, number).reserved is not None
            common.set_meta(
                active, number, container=claude_docker.container_name(number)
            )
            common.append_chunk(
                store, number, "job_event", "stub container launched", conn=active
            )
        return True

    monkeypatch.setattr(claude_docker, "_launch_safe", launch)
    monkeypatch.setattr(claude_docker, "_inspect", lambda _: ("exited", 0, False))
    monkeypatch.setattr(claude_docker, "_logs_tail", lambda _: "stub output")
    monkeypatch.setattr(
        claude_docker,
        "_podman",
        lambda args, **_: subprocess.CompletedProcess(args, 0, "", ""),
    )
    reaped = Mock()
    monkeypatch.setattr(claude_docker, "_reap", reaped)
    monkeypatch.setattr(
        claude_docker._sandbox_harvest, "summarize", lambda _: "stub harvest"
    )
    # Keep the harvest boundary's return shape used by the short-run warning.
    monkeypatch.setattr(
        claude_docker._sandbox_harvest, "harvest_out", lambda *a, **k: Mock(empty=False)
    )
    assert claude_docker.run_claude_docker_pass(store, limit=1) == {
        "claimed": 1,
        "ok": 1,
        "failed": 0,
    }
    assert launched == [run.id]
    assert _get(conn, run.id).state == "running"
    assert claude_docker.run_claude_docker_pass(store, limit=1) == {
        "claimed": 0,
        "ok": 1,
        "failed": 0,
    }
    reaped.assert_called_once_with(claude_docker.container_name(run.id))
    _assert_finished(store, conn, run.id)
    assert claude_docker._duration_seconds(store, run.id) is not None
    assert not claude_docker._job_is_live(store, run.id)


class _SessionAPI:
    def __init__(self) -> None:
        self.polled: list[str] = []

    def create_session(self, org_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("an adopted session must never be minted again")

    def get_session(self, org_id: str, session_id: str) -> dict[str, Any]:
        self.polled.append(session_id)
        return {"session_id": session_id, "status": "exit", "status_detail": "finished"}

    def terminate_session(self, org_id: str, session_id: str) -> None:
        raise AssertionError("a clean session must not be terminated")


def test_devin_pass_adopts_polls_and_refunds(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    _spec(monkeypatch)
    _resources(store)
    run = _mint(
        store,
        conn,
        "devin_api",
        meta_extra={"requires": {"gpu": 1}, "devin_session_id": "stub-session"},
    )
    conn.commit()
    api = _SessionAPI()
    assert devin_api.run_devin_api_pass(store, limit=1, enabled=True, api=api) == {
        "claimed": 1,
        "ok": 1,
        "failed": 0,
        "parked": 0,
    }
    assert api.polled == []
    assert _get(conn, run.id).state == "running"
    assert devin_api.run_devin_api_pass(store, limit=1, enabled=True, api=api) == {
        "claimed": 0,
        "ok": 1,
        "failed": 0,
        "parked": 0,
    }
    assert api.polled == ["stub-session"]
    assert _assert_finished(store, conn, run.id).data["devin"]["status"] == "exit"


@pytest.mark.parametrize("executor", ["devin_api", "claude_docker"])
def test_requeue_yields_and_refunds(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    executor: str,
) -> None:
    conn = job_store_connection
    _spec(monkeypatch)
    _resources(store)
    run = _mint(store, conn, executor, meta_extra={"requires": {"gpu": 1}})
    assert (
        common.claim_executor_jobs(conn, executor=executor, limit=1, node=HOLDER.host)[
            0
        ][0]
        == run.id
    )
    conn.commit()
    if executor == "devin_api":
        devin_api._requeue(store, run.id, "retry later")
    else:
        claude_docker._requeue_for_stage(store, run.id, 123, first=True)
    yielded = _get(conn, run.id)
    assert yielded.state == "yielded"
    assert yielded.claimed_by is None and yielded.lease_until is None
    assert yielded.reserved is None
    assert store.resource_slots_for_host(HOLDER.host)[0].free == 1
    assert jobrun.history(conn, [run.id], names=["job.event"])
    if executor == "claude_docker":
        assert yielded.data["stage_job"] == 123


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
    assert jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    assert ssh_node._persist_detached_handle(
        conn, run.id, jobapi.run_meta(run), None, handle
    )
    conn.commit()
    return _get(conn, run.id)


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
    assert recorded.call_args.args[1:] == (run.id, HOLDER, handle)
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
    assert run_state.finish(store, run.id, "succeeded", conn=conn)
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


def test_stage_reads_the_newest_run_and_pending_state(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    key = _sandbox_stage.idem_key(HOLDER.host, ["sample"])
    old = _mint(store, conn, "claude_docker", job_type="sandbox_run", idem_key=key)
    assert jobrun.take(conn, old.id, HOLDER, timedelta(minutes=5))
    assert run_state.finish(store, old.id, "failed", conn=conn)
    newer = _mint(store, conn, "claude_docker", job_type="sandbox_run", idem_key=key)
    latest = _sandbox_stage._latest(conn, key)
    assert latest is not None and latest.ref_id == newer.id and latest.pending
    conn.commit()
    assert _sandbox_stage.get_stage(store, newer.id) == latest
    assert _sandbox_stage.find_or_mint(store, HOLDER.host, ["sample"]) == latest


@pytest.mark.parametrize("mode", ["build", "run", "script"])
@pytest.mark.parametrize("owns_run", [False, True])
def test_docker_launch_stamps_deadline(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    owns_run: bool,
) -> None:
    conn = job_store_connection
    _spec(monkeypatch)
    params = {
        "prompt": "test",
        "code": "pass",
        "artifact": 1,
        "model": "claude-sonnet-4-5",
        "resources": {"wall_seconds": 120},
    }
    run = _mint(store, conn, "claude_docker", params=params)
    assert jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    conn.commit()
    if not owns_run:
        monkeypatch.setattr(
            run_state,
            "_holder",
            lambda: Holder(HOLDER.host, HOLDER.process, "stale-boot"),
        )
    monkeypatch.setattr(claude_docker.time, "time", lambda: PAST.timestamp())
    monkeypatch.setattr(claude_docker, "_podman", _forbid)
    monkeypatch.setattr(claude_docker, "_podman_bin", lambda: "podman")
    monkeypatch.setattr(claude_docker, "_reap", lambda _: None)
    launch = Mock(return_value=SimpleNamespace(returncode=0, stdout="container-id"))
    monkeypatch.setattr(claude_docker.subprocess, "run", launch)
    monkeypatch.setattr(
        claude_docker,
        "_staged_deps",
        lambda *a, **k: _sandbox_script.StagedDeps("", "test-lock", tmp_path, True),
    )
    monkeypatch.setattr(
        _sandbox_harvest,
        "stage_run_artifact",
        lambda *a, **k: {"run_recipe": {"cmd": "true"}},
    )
    meta = jobapi.run_meta(run)
    if mode == "build":
        claude_docker._launch_build(store, run.id, params, HOLDER.host, meta)
    elif mode == "run":
        claude_docker._launch_run(store, run.id, params, HOLDER.host, meta)
    else:
        claude_docker._launch_script(store, run.id, params, HOLDER.host, meta=meta)
    launch.assert_called_once()
    launched = _get(conn, run.id)
    assert launched.deadline == (PAST + timedelta(seconds=120) if owns_run else None)
    assert "deadline" not in (launched.data or {})
    if owns_run:
        assert launched.data["container_id"] == "container-id"
    else:
        assert launched.data == run.data


@pytest.mark.parametrize("owns_run", [False, True])
def test_devin_launch_stamps_deadline(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    owns_run: bool,
) -> None:
    conn = job_store_connection
    _spec(monkeypatch)
    run = _mint(
        store,
        conn,
        "devin_api",
        params={"prompt": "test", "resources": {"wall_seconds": 120}},
    )
    assert jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    conn.commit()
    if not owns_run:
        monkeypatch.setattr(
            run_state,
            "_holder",
            lambda: Holder(HOLDER.host, HOLDER.process, "stale-boot"),
        )
    monkeypatch.setattr(devin_api.time, "time", lambda: PAST.timestamp())
    api = Mock(spec=_SessionAPI)
    api.create_session.return_value = {"session_id": "stub-session"}
    assert devin_api._launch(store, run.id, jobapi.run_meta(run), api, "test-org") == (
        "ok" if owns_run else "queued"
    )
    api.create_session.assert_called_once()
    launched = _get(conn, run.id)
    assert launched.deadline == (PAST + timedelta(seconds=120) if owns_run else None)
    assert "deadline" not in (launched.data or {})
    if owns_run:
        assert launched.data["devin_session_id"] == "stub-session"
    else:
        assert launched.data == run.data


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
    assert jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    conn.commit()
    ctx = claude_inproc._build_dispatch_context(
        store, run.id, "test", jobapi.run_meta(run)
    )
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
    submit.assert_called_once()
    launched = _get(conn, run.id)
    expected = PAST + timedelta(seconds=120 + ssh_node._LEASE_MARGIN_S)
    assert launched.deadline == (expected if owns_run else None)
    if owns_run:
        assert launched.handle == handle and launched.handle_open
    else:
        assert launched.handle is None and not launched.handle_open
    assert dropped.call_count == int(not owns_run)
    assert "deadline" not in launched.data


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
    ctx = claude_inproc._build_dispatch_context(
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


def test_harvest_attaches_artifact_and_updates_run_and_core_parent(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from precis import config

    conn = job_store_connection
    parent = bind(conn, actor=jobapi.WORKER_ACTOR).put("job", title="harvest parent")
    run = _mint(store, conn, "claude_docker", parent_id=parent.id)
    conn.commit()
    work = tmp_path / "work"
    (work / "out").mkdir(parents=True)
    (work / "out" / "result.txt").write_text("stub result\n", encoding="utf-8")
    monkeypatch.setattr(config, "load_config", lambda: SimpleNamespace(root=None))
    attach = Mock(wraps=jobrun.attach)
    monkeypatch.setattr(jobrun, "attach", attach)
    result = _sandbox_harvest.harvest_out(
        store,
        job_ref_id=run.id,
        container_name="test-container",
        work_dir=work,
        image="test-image",
        model="test-model",
        artifact_store_root=tmp_path / "artifacts",
    )
    assert result.folder_ref_id is not None and result.artifact is not None
    assert result.n_artifact_files == 1 and result.n_projected == 0
    assert _sandbox_harvest.verify_artifact(
        result.artifact["sha256"], root=tmp_path / "artifacts"
    )
    harvested = _get(conn, run.id)
    assert harvested.data["artifact"] == result.artifact
    assert harvested.data["harvest_folder_id"] == result.folder_ref_id
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    parent_now = content.get(parent.id)[0]
    assert isinstance(parent_now.data, dict)
    assert parent_now.data["sandbox_harvest_folder_id"] == result.folder_ref_id
    attach.assert_called_once()
    assert attach.call_args.args[1:4] == (run.id, "harvest.json", "application/json")
    attached = json.loads(attach.call_args.args[4])
    assert attached["folder_ref_id"] == result.folder_ref_id
    assert attached["artifact"] == result.artifact
    assert store.count_refs(kind="job") == 0
