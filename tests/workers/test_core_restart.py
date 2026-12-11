"""Core holder advertisements and detached polling survive worker restarts."""

from __future__ import annotations

import subprocess
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest

from precis import jobapi, jobrun, liveness
from precis.content import bind
from precis.jobrun import owner_hold
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.testing.content import register_type, registry_rows
from precis.workers import (
    capability_probe,
    claim_gates,
    claim_pause,
    heartbeat,
    pass_runs,
    reclaim_guard,
    service_config,
    serving_metrics,
)
from precis.workers.executors import _common as common
from precis.workers.executors import ssh_node
from precis.workers.job_types import (
    ci_red_digest,
    land_slice,
    pin_bump,
    release_confirm,
    release_cut,
    repo_release,
    run_slice,
)
from tests.test_claim_order import _run
from tests.test_jobrun_claim import _claim
from tests.test_land_slice import FULL_SHA, seams
from tests.test_ssh_node_executor import _spec

job_database = fixtures.job_database
job_connection = fixtures.job_connection
job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled
land_seams = seams
OLD = jobrun.Holder("maple", "worker", "first")
NEW = jobrun.Holder("maple", "worker", "second")
LEASE = timedelta(hours=1)


@pytest.fixture
def land_spawn(land_seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Use the real land and detached launchers; stand only spawn and probes."""
    monkeypatch.setattr(land_slice, "_launch", land_seams["real_launch"])
    monkeypatch.setattr(run_slice, "_process_identity", lambda *a: None)
    monkeypatch.setattr(run_slice, "_darwin_process_identity", lambda *a: None)
    spawn = Mock(return_value=5151)
    monkeypatch.setattr(run_slice.admission, "spawn", spawn)
    return spawn


@pytest.fixture
def native_worker(
    job_connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> Store:
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (NEW.boot, NEW.process, NEW.host)
    )
    return cast(
        Store,
        Mock(pool=SimpleNamespace(connection=lambda: nullcontext(job_connection))),
    )


def _running(connection: psycopg.Connection[Any]) -> int:
    number, created = jobrun.put(
        connection, "alpha", "ssh_node", "writer", target_host=OLD.host
    )
    assert created
    assert jobrun.take(connection, number, OLD, LEASE)
    return number


def _stub_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(heartbeat, "collect_loads", lambda: (None, None, None))
    for name in (
        "collect_mem_used_pct",
        "read_temp_c",
        "collect_compressor_mb",
        "collect_mem_free_mb",
        "collect_vram_free_mb",
        "collect_vram_free_cards_mb",
        "_served_code_sha",
    ):
        monkeypatch.setattr(heartbeat, name, lambda: None)
    for name in (
        "collect_top_cpu",
        "collect_worker_units",
        "collect_unit_memory",
        "_collect_containers",
    ):
        monkeypatch.setattr(heartbeat, name, lambda: [])
    monkeypatch.setattr(heartbeat, "_probe_nas", lambda: {})
    monkeypatch.setattr(heartbeat, "_container_mem_snapshot", lambda *args: {})
    monkeypatch.setattr(heartbeat, "_admission_census", lambda *args: {})
    monkeypatch.setattr(heartbeat, "collect_slices_running", lambda *args: None)
    monkeypatch.setattr(heartbeat, "_report_resource_slots", lambda *args: "n/a")
    monkeypatch.setattr(capability_probe, "_total_mem_mb", lambda: None)
    monkeypatch.setattr(capability_probe, "mem_reserve_mb", lambda: 0)
    monkeypatch.setattr(capability_probe, "gate_image_lock_state", lambda: None)
    monkeypatch.setattr(serving_metrics, "collect_serving_snapshot", lambda: {})


@pytest.mark.parametrize("startup", [False, True])
def test_heartbeat_reclaims_an_unexpired_run_without_fresh_queued_work(
    job_connection: psycopg.Connection[Any],
    native_worker: Store,
    monkeypatch: pytest.MonkeyPatch,
    startup: bool,
) -> None:
    """Publishing the new boot must precede the next claim's candidate scan."""
    number = _running(job_connection)
    before = jobrun.get(job_connection, number)
    assert before is not None and before.lease_until is not None
    assert before.lease_until > datetime.now(UTC)
    assert jobrun.candidates(job_connection, "ssh_node", NEW.host, 1) == []
    job_connection.commit()
    _stub_probes(monkeypatch)
    monkeypatch.setattr(heartbeat, "_boot_id", NEW.boot)
    monkeypatch.setattr(heartbeat, "_boot_process", NEW.process)
    monkeypatch.setattr(
        heartbeat, "_resolve_process_name_for_boot", lambda: NEW.process
    )
    if startup:
        heartbeat.advertise_boot_id_now(native_worker, host="maple-reporting")
    else:
        heartbeat._collect_and_upsert(native_worker, "maple-reporting")
    claimed = _claim(
        job_connection,
        executor="ssh_node",
        holder=NEW,
        now=datetime.now(UTC),
    )
    assert [run.id for run in claimed.runs] == [number]
    assert claimed.runs[0].claimed_by == NEW
    assert claimed.runs[0].reclaims == 1
    assert before.lease_until > datetime.now(UTC)


def test_detached_poll_takes_dead_holder_before_plugin_writes(
    job_connection: psycopg.Connection[Any],
    native_worker: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A watcher must acquire the holder before a plugin can finalize work."""
    # This narrow holder fixture has no legacy service_config relation.
    monkeypatch.setattr(service_config, "reserve_active", lambda *a: False)
    number = _running(job_connection)
    handle = {"pid": 1234, "cwd": "scratch/attempt"}
    assert jobrun.handle_set(job_connection, number, OLD, handle)
    job_connection.commit()
    assert ssh_node._polling_jobs(native_worker, NEW.host) == []
    jobrun.holder_beat(job_connection, NEW)
    jobs = ssh_node._polling_jobs(native_worker, NEW.host)
    assert [job[0] for job in jobs] == [number]
    assert jobs[0][2]["compute_handle"] == handle
    adopted = jobrun.get(job_connection, number)
    assert adopted is not None and adopted.claimed_by == NEW
    assert jobrun.finish(job_connection, number, NEW, "failed")


@pytest.fixture
def core_worker(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    job_run_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Store:
    monkeypatch.setenv("PRECIS_CORE_KINDS", "todo,gripe")
    monkeypatch.setenv("PRECIS_NODE", NEW.host)
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (NEW.boot, NEW.process, NEW.host)
    )
    monkeypatch.setattr(common, "reserve_host", lambda: NEW.host)
    monkeypatch.setattr(common, "installed_job_types", lambda: ["alpha"])
    monkeypatch.setattr(common, "_note_uninstalled_job_types", lambda *a: None)
    monkeypatch.setattr(ssh_node, "_watch_lock", lambda *a: nullcontext(True))
    monkeypatch.setattr(ssh_node, "_reap_detached_orphans", lambda *a: 0)
    monkeypatch.setattr(ssh_node, "_run_tidy_hooks", lambda *a: None)
    fixtures.seed_actor(job_store_connection, jobapi.WORKER_ACTOR)
    if "todo" not in registry_rows(job_store_connection):
        register_type(job_store_connection, type="todo", code="td")
    if "todo_comment" not in registry_rows(job_store_connection):
        register_type(job_store_connection, type="todo_comment", code="tc")
    job_store_connection.commit()
    return store


def _detached_run(
    connection: psycopg.Connection[Any],
    parent: int,
    holder: jobrun.Holder = OLD,
    **values: Any,
) -> int:
    # gr8888659 round 7 (rule iii): a land run carries its admission — the
    # commit its cut recorded, which the seams' tree HEAD answers
    values.setdefault(
        "data",
        {land_slice.LAND_START_KEY: {"head": FULL_SHA, "ref": "test-admission"}},
    )
    number, created = jobrun.put(
        connection,
        "alpha",
        "ssh_node",
        jobapi.WORKER_ACTOR,
        parent=parent,
        target_host=NEW.host,
        deadline=datetime.now(UTC) + LEASE,
        **values,
    )
    assert created
    assert jobrun.take(
        connection,
        number,
        holder,
        LEASE,
        reserved={"compute": "detached"},
        code="original",
    )
    assert jobrun.handle_set(connection, number, holder, {"not_before": "later"})
    return number


@pytest.mark.db
@pytest.mark.parametrize("blocked", ["reserve", "parent", "admission"])
@pytest.mark.parametrize("dead", ["restart", "lease"])
def test_pass_harvests_all_dead_claims_despite_new_work_gates(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    blocked: str,
    dead: str,
) -> None:
    connection = job_store_connection
    parent = bind(connection, actor=jobapi.WORKER_ACTOR).put(
        "todo", tags=["halt"] if blocked == "parent" else []
    )
    numbers = [_detached_run(connection, parent.id) for _ in range(4)]
    queued, _ = jobrun.put(
        connection,
        "alpha",
        "ssh_node",
        jobapi.WORKER_ACTOR,
        parent=parent.id,
        target_host=NEW.host,
    )
    if dead == "restart":
        jobrun.holder_beat(connection, NEW)
    else:
        # A stopped lane need not advertise a new boot: use core's lease rule.
        for number in numbers:
            fixtures.seed_run_fields(
                connection, number, lease_until=datetime(2000, 1, 1, tzinfo=UTC)
            )
    connection.commit()
    if blocked == "reserve":
        service_config.set_reserve(core_worker, NEW.host)
    elif blocked == "parent":
        waiting = jobrun.get(connection, queued)
        assert waiting is not None
        assert claim_pause.paused_parents(connection, [waiting]) == {queued}
        connection.commit()
    else:
        monkeypatch.setattr(claim_gates.Gates, "admit", lambda *a: None)
    harvested = []

    def poll(ctx: Any, handle: Any) -> bool:
        with ctx.store.tx() as conn:
            held = jobrun.get(conn, ctx.ref_id)
            assert held is not None and held.claimed_by == NEW
            assert held.code == "original"
            assert held.reserved == {"compute": "detached"}
            assert reclaim_guard.churn(held).counted == 0
        # Exercise the holder checks used by a real plugin's harvest.
        ctx.set_meta(compute_handle={**handle, "harvested": True})
        ctx.set_meta(deadline=(datetime.now(UTC) + LEASE).timestamp())
        ctx.result("job_result", under=parent.id, text="harvested detached result")
        ctx.set_status("succeeded")
        harvested.append(ctx.ref_id)
        return True

    spec = _spec(
        submit=Mock(side_effect=AssertionError("already submitted")), poll=poll
    )
    monkeypatch.setattr(ssh_node, "get_job_type", lambda name: spec)
    assert ssh_node.run_ssh_node_pass(core_worker, limit=1) == {
        "claimed": 0,
        "ok": 4,
        "failed": 0,
    }
    assert harvested == numbers
    for number in numbers:
        run = jobrun.get(connection, number)
        assert run is not None and run.state == "succeeded"
        assert run.handle["harvested"] is True
        assert run.reclaims == 1
        assert run.reserved is None
    waiting = jobrun.get(connection, queued)
    assert waiting is not None and waiting.state == "queued"
    results = bind(connection, actor=jobapi.WORKER_ACTOR).find(
        types="job_result", under=parent.id, mark=None
    )
    assert isinstance(results, list)
    assert len(results) == 4


@pytest.mark.db
def test_pass_leaves_live_peer_claim_alone_and_polls_own_run(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = job_store_connection
    parent = bind(connection, actor=jobapi.WORKER_ACTOR).put("todo")
    peer = jobrun.Holder(NEW.host, "peer", "alive")
    other = _detached_run(connection, parent.id, peer)
    mine = _detached_run(connection, parent.id, NEW)
    connection.commit()
    service_config.set_reserve(core_worker, NEW.host)
    polled = []

    def poll(ctx: Any, handle: Any) -> bool:
        polled.append(ctx.ref_id)
        ctx.set_status("succeeded")
        return True

    spec = _spec(
        submit=Mock(side_effect=AssertionError("already submitted")), poll=poll
    )
    monkeypatch.setattr(ssh_node, "get_job_type", lambda name: spec)
    assert ssh_node.run_ssh_node_pass(core_worker) == {
        "claimed": 0,
        "ok": 1,
        "failed": 0,
    }
    assert polled == [mine]
    untouched = jobrun.get(connection, other)
    assert untouched is not None and untouched.claimed_by == peer
    assert untouched.state == "running" and untouched.reclaims == 0


@pytest.mark.db
@pytest.mark.parametrize("blocked", ["reserve", "parent", "record", "admission", "own"])
@pytest.mark.parametrize("pause_tag", ["halt", "waiting-for:operator"])
def test_parked_land_takeover_keeps_launch_gates(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    land_seams: dict[str, Any],
    land_spawn: Mock,
    monkeypatch: pytest.MonkeyPatch,
    blocked: str,
    pause_tag: str,
) -> None:
    """A second blocked pass must not escape the takeover's launch veto."""
    connection = job_store_connection
    content = bind(connection, actor=jobapi.WORKER_ACTOR)
    parent = content.put("todo", tags=[pause_tag] if blocked == "parent" else [])
    number = _detached_run(
        connection,
        parent.id,
        NEW if blocked == "own" else OLD,
        thing=blocked == "record",
        params={"todo_id": parent.id, "branch": "slice/test"},
    )
    handle = {
        "not_before": "2000-01-01T00:00:00Z",
        "flag": "--checked",
        "worktree": str(land_seams["tree"]),
        "subject": "test land",
        "deadline": (datetime.now(UTC) + LEASE).timestamp(),
    }
    assert jobrun.handle_set(
        connection, number, NEW if blocked == "own" else OLD, handle
    )
    before = jobrun.get(connection, number)
    assert before is not None
    original_deadline = before.deadline
    if blocked == "record":
        assert before.record is not None
        content.tag(before.record, add=[pause_tag])
    jobrun.holder_beat(connection, NEW)
    connection.commit()
    if blocked in ("reserve", "own"):
        service_config.set_reserve(core_worker, NEW.host)
    elif blocked == "admission":
        monkeypatch.setattr(claim_gates.Gates, "admit", lambda *a: None)
    spec = _spec(
        submit=Mock(side_effect=AssertionError("already submitted")),
        poll=land_slice.poll,
    )
    monkeypatch.setattr(ssh_node, "get_job_type", lambda name: spec)
    for _ in range(2 if blocked not in ("own", "admission") else 1):
        assert ssh_node.run_ssh_node_pass(core_worker) == {
            "claimed": 0,
            "ok": 0,
            "failed": 0,
        }
        run = jobrun.get(connection, number)
        assert run is not None and run.state == "running" and run.claimed_by == NEW
        if blocked in ("own", "admission"):
            break
        land_spawn.assert_not_called()
        assert (
            run.handle_open and "not_before" in run.handle and "pid" not in run.handle
        )
        assert run.deadline == original_deadline
    if blocked == "reserve":
        service_config.clear_reserve(core_worker, NEW.host)
    elif blocked in ("parent", "record"):
        record_id = parent.id if blocked == "parent" else before.record
        assert record_id is not None
        content.tag(record_id, remove=[pause_tag])
        connection.commit()
    if blocked not in ("own", "admission"):
        assert ssh_node.run_ssh_node_pass(core_worker) == {
            "claimed": 0,
            "ok": 0,
            "failed": 0,
        }
    land_spawn.assert_called_once()
    run = jobrun.get(connection, number)
    assert run is not None and run.state == "running" and run.handle_open
    assert run.handle["pid"] == 5151 and "not_before" not in run.handle


@pytest.mark.db
@pytest.mark.parametrize("on", ["parent", "record"])
def test_a_held_owners_parked_land_is_taken_watch_only_until_release(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    land_seams: dict[str, Any],
    land_spawn: Mock,
    monkeypatch: pytest.MonkeyPatch,
    on: str,
) -> None:
    """job/0011: a hold row alone (no pause tag) lets a dead holder's open-handle
    run be taken, but the taker launches nothing while the owner is held."""
    connection = job_store_connection
    content = bind(connection, actor=jobapi.WORKER_ACTOR)
    parent = content.put("todo")
    number = _detached_run(
        connection,
        parent.id,
        OLD,
        thing=on == "record",
        params={"todo_id": parent.id, "branch": "slice/test"},
    )
    handle = {
        "not_before": "2000-01-01T00:00:00Z",
        "flag": "--checked",
        "worktree": str(land_seams["tree"]),
        "subject": "test land",
        "deadline": (datetime.now(UTC) + LEASE).timestamp(),
    }
    assert jobrun.handle_set(connection, number, OLD, handle)
    before = jobrun.get(connection, number)
    assert before is not None
    owner = parent.id if on == "parent" else before.record
    assert owner is not None
    owner_hold.hold(connection, [owner], "paused", jobapi.WORKER_ACTOR)
    jobrun.holder_beat(connection, NEW)
    connection.commit()
    spec = _spec(
        submit=Mock(side_effect=AssertionError("already submitted")),
        poll=land_slice.poll,
    )
    monkeypatch.setattr(ssh_node, "get_job_type", lambda name: spec)
    for _ in range(2):
        assert ssh_node.run_ssh_node_pass(core_worker) == {
            "claimed": 0,
            "ok": 0,
            "failed": 0,
        }
        run = jobrun.get(connection, number)
        assert run is not None and run.state == "running" and run.claimed_by == NEW
        land_spawn.assert_not_called()
        assert (
            run.handle_open and "not_before" in run.handle and "pid" not in run.handle
        )
        assert run.deadline == before.deadline
    owner_hold.release(connection, [owner])
    connection.commit()
    assert ssh_node.run_ssh_node_pass(core_worker) == {
        "claimed": 0,
        "ok": 0,
        "failed": 0,
    }
    land_spawn.assert_called_once()
    run = jobrun.get(connection, number)
    assert run is not None and run.state == "running" and run.handle_open
    assert run.handle["pid"] == 5151 and "not_before" not in run.handle


@pytest.mark.db
@pytest.mark.parametrize(
    "outcome",
    ["harvest", "relaunch", "verify", "verify-cancel", "verify-deadline", "chokepoint"],
)
def test_reserved_takeover_observes_live_land_without_restarting(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    land_seams: dict[str, Any],
    land_spawn: Mock,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    connection = job_store_connection
    parent = bind(connection, actor=jobapi.WORKER_ACTOR).put("todo")
    number = _detached_run(connection, parent.id, params={"todo_id": parent.id})
    tree = land_seams["tree"]
    # round 7a-2 (c): a poll refuses evidence outside the lander's own ops
    # dir (a tree's scratch is the branch's), so the run files live there
    run_dir = run_slice.ops_root() / "run-test"
    run_dir.mkdir(parents=True)
    exit_file = run_dir / "land_slice.exit"
    log_file = run_dir / "land_slice.log"
    handle = {
        "pid": 4242,
        "pgid": 4242,
        "boot_id": "boot",
        "start_time": 123,
        "worktree": str(tree),
        "flag": "--checked",
        "subject": "test land",
        "exit_file": str(exit_file),
        "log": str(log_file),
    }
    assert jobrun.handle_set(connection, number, OLD, handle)
    exit_file.write_text("0", encoding="utf-8")
    jobrun.holder_beat(connection, NEW)
    connection.commit()
    service_config.set_reserve(core_worker, NEW.host)

    def poll(ctx: Any, current: dict[str, Any]) -> bool:
        if outcome == "harvest":
            assert current["pid"] == 4242
            ctx.result("job_result", under=parent.id, text="live result harvested")
            ctx.set_status("succeeded")
            return True
        if outcome == "relaunch":
            # The real red-on-main transition deletes the completed exit and
            # requests --quick. Its ship chokepoint must return a parked handle.
            return land_slice._land_without_main_reds(
                ctx,
                current,
                ctx.meta["params"],
                ["tests/test_x.py::test_x"],
                why="the checked selection is full",
            )
        if outcome.startswith("verify"):
            verify = land_slice._launch_verify(
                tree,
                ["tests/test_x.py::test_x"],
                phase="alone",
                run_tree=tree,
                store=ctx.store,
                job_id=ctx.ref_id,
            )
            assert verify is not None
            land_slice._promote_verify(current, verify)
            ctx.set_meta(compute_handle=current, compute_handle_released=False)
            return False
        # A caller that skips higher-level helpers still cannot reach spawn.
        current.clear()
        current.update({"phase": "next", "pid": 9999})
        ctx.set_meta(compute_handle=current, compute_handle_released=True)
        run_slice._launch(
            ["compute"],
            cwd=tree,
            stdin=None,
            log=log_file,
            exit_file=exit_file,
            env={},
            store=ctx.store,
            job_id=ctx.ref_id,
        )
        raise AssertionError("the shared launch guard must return to the executor")

    spec = _spec(
        submit=Mock(side_effect=AssertionError("already submitted")), poll=poll
    )
    monkeypatch.setattr(ssh_node, "get_job_type", lambda name: spec)
    assert ssh_node.run_ssh_node_pass(core_worker) == {
        "claimed": 0,
        "ok": int(outcome == "harvest"),
        "failed": 0,
    }
    land_spawn.assert_not_called()
    run = jobrun.get(connection, number)
    assert run is not None
    assert run.state == ("succeeded" if outcome == "harvest" else "running")
    if outcome == "harvest":
        results = bind(connection, actor=jobapi.WORKER_ACTOR).find(
            types="job_result",
            under=parent.id,
            mark=None,
        )
        assert isinstance(results, list) and len(results) == 1
    elif outcome == "relaunch":
        assert run.handle == handle and run.handle_open
        assert exit_file.read_text(encoding="utf-8") == "0"
    elif outcome.startswith("verify"):
        assert run.handle_open and "launch_pending" in run.handle["verify"]
        assert "not_before" in run.handle and "pid" not in run.handle
        if outcome != "verify":
            if outcome == "verify-cancel":
                assert jobrun.cancel(connection, number) == "cancel_requested"
            else:
                assert jobrun.deadline(
                    connection, number, datetime(2000, 1, 1, tzinfo=UTC), NEW
                )
            connection.commit()
            monkeypatch.setattr(
                ssh_node,
                "get_job_type",
                lambda name: replace(
                    _spec(submit=Mock(), poll=land_slice.poll), kill=Mock()
                ),
            )
            assert ssh_node.run_ssh_node_pass(core_worker) == {
                "claimed": 0,
                "ok": 1,
                "failed": 0,
            }
            stopped = jobrun.get(connection, number)
            assert stopped is not None and not stopped.handle_open
            assert stopped.state == (
                "cancelled" if outcome == "verify-cancel" else "failed"
            )
            land_spawn.assert_not_called()
            return
        # The real verify poll resumes the parked launch as soon as unblocked.
        service_config.clear_reserve(core_worker, NEW.host)
        monkeypatch.setattr(
            ssh_node,
            "get_job_type",
            lambda name: _spec(submit=Mock(), poll=land_slice.poll),
        )
        assert ssh_node.run_ssh_node_pass(core_worker) == {
            "claimed": 0,
            "ok": 0,
            "failed": 0,
        }
        land_spawn.assert_called_once()
    else:
        assert run.handle == handle and run.handle_open


@pytest.mark.db
def test_carried_head_takeover_veto_precedes_remote_delete(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real retry must not delete its ref then restore a pre-retry handle."""
    connection = job_store_connection
    parent = bind(connection, actor=jobapi.WORKER_ACTOR).put("todo")
    number = _detached_run(connection, parent.id, params={"todo_id": parent.id})
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "round").touch()
    exit_file, log_file = tmp_path / "abandon.exit", tmp_path / "abandon.log"
    exit_file.write_text("1", encoding="utf-8")
    log_file.write_text(
        "release/r7 carries commits not on origin/main", encoding="utf-8"
    )
    handle = {
        "pid": 4242,
        "root": str(tmp_path),
        "phase": "abandon",
        "phase_branch": "release/r7",
        "phase_branch_tip": "a" * 40,
        "n": 7,
        "log": str(log_file),
        "exit_file": str(exit_file),
    }
    assert jobrun.handle_set(connection, number, OLD, handle)
    jobrun.holder_beat(connection, NEW)
    connection.commit()
    service_config.set_reserve(core_worker, NEW.host)
    git = Mock(return_value=subprocess.CompletedProcess([], 0, "b" * 40, ""))
    spawn = Mock(return_value=5151)
    monkeypatch.setattr(release_cut, "_tooling_git", git)
    monkeypatch.setattr(release_cut, "_launch", spawn)
    monkeypatch.setattr(release_cut, "_run_dir", lambda: tmp_path)
    monkeypatch.setattr(run_slice, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(run_slice, "_process_identity", lambda *a: None)
    monkeypatch.setattr(
        ssh_node,
        "get_job_type",
        lambda name: _spec(submit=Mock(), poll=release_cut.poll),
    )
    for _ in range(2):
        assert ssh_node.run_ssh_node_pass(core_worker) == {
            "claimed": 0,
            "ok": 0,
            "failed": 0,
        }
        run = jobrun.get(connection, number)
        assert run is not None and run.state == "running" and run.handle_open
        assert run.handle == handle and not run.data.get("attempt_free")
        git.assert_not_called()
        spawn.assert_not_called()
        assert exit_file.read_text(encoding="utf-8") == "1"
    service_config.clear_reserve(core_worker, NEW.host)
    assert ssh_node.run_ssh_node_pass(core_worker) == {
        "claimed": 0,
        "ok": 0,
        "failed": 0,
    }
    deletes = [c.args[1] for c in git.call_args_list if c.args[1][0] == "push"]
    assert deletes == [
        [
            "push",
            "-q",
            f"--force-with-lease=refs/heads/release/r7:{'a' * 40}",
            "origin",
            ":refs/heads/release/r7",
        ]
    ]
    spawn.assert_called_once()
    run = jobrun.get(connection, number)
    assert run is not None and run.state == "running" and run.handle_open
    assert run.handle["carried_retry"] and run.handle["pid"] == 5151


@pytest.mark.db
@pytest.mark.parametrize(
    "transition",
    [
        "pin-resolve",
        "pin-derive",
        "pin-handoff",
        "confirm",
        "repo-lease",
        "repo-check",
        "digest",
        "main-probe",
    ],
)
def test_blocked_takeover_defers_transition_side_effects(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
) -> None:
    """Transient preflight faults and completed-phase cleanup wait for launch."""
    connection = job_store_connection
    parent = bind(connection, actor=jobapi.WORKER_ACTOR).put("todo")
    number = _detached_run(
        connection, parent.id, params={"todo_id": parent.id, "repo": "catpath"}
    )
    exit_file = tmp_path / "phase.exit"
    exit_file.write_text("0", encoding="utf-8")
    phase = {
        "pin-resolve": pin_bump.RESOLVE_PHASE,
        "pin-derive": pin_bump.DERIVE_PHASE,
        "pin-handoff": pin_bump.HANDOFF_PHASE,
        "confirm": "confirm",
        "repo-lease": repo_release._rl.LEASE_PHASE,
        "repo-check": repo_release.CHECK_PHASE,
    }.get(transition, "completed")
    handle = {"phase": phase, "repo": "catpath", "exit_file": str(exit_file)}
    assert jobrun.handle_set(connection, number, OLD, handle)
    jobrun.holder_beat(connection, NEW)
    connection.commit()
    service_config.set_reserve(core_worker, NEW.host)
    monkeypatch.setattr(run_slice, "slice_root", lambda: tmp_path)
    monkeypatch.setattr(run_slice, "slice_root_for", lambda *a: tmp_path)
    network = Mock(side_effect=OSError("transient network failure"))
    lease = Mock(side_effect=AssertionError("lease taken while blocked"))
    signal = Mock(side_effect=AssertionError("old phase signalled while blocked"))
    event = Mock(side_effect=AssertionError("confirmation recorded while blocked"))
    monkeypatch.setattr(pin_bump, "_precis_tip", network)
    monkeypatch.setattr(run_slice, "fetch_base_tip", network)
    monkeypatch.setattr(repo_release._repo_lease, "acquire", lease)
    monkeypatch.setattr(repo_release._repo_lease, "want", lease)
    monkeypatch.setattr(pin_bump, "_reap_group", signal)
    monkeypatch.setattr(release_confirm._release, "record_confirm", event)
    monkeypatch.setattr(ci_red_digest, "_run_state", network)
    monkeypatch.setattr(land_slice._slice_ws, "sync_hub", network)

    def poll(ctx: Any, current: dict[str, Any]) -> bool:
        if transition.startswith("pin-"):
            return pin_bump.poll(ctx, current)
        if transition == "confirm":
            return release_confirm.poll(ctx, current)
        if transition.startswith("repo-"):
            return repo_release.poll(ctx, current)
        if transition == "digest":
            return ci_red_digest._infra_done(ctx, current, parent.id, "500", [], {}, "")
        return land_slice._start_main_verify(ctx, current, {"ids": ["tests/test_x.py"]})

    monkeypatch.setattr(
        ssh_node, "get_job_type", lambda name: _spec(submit=Mock(), poll=poll)
    )
    for _ in range(2):
        assert ssh_node.run_ssh_node_pass(core_worker) == {
            "claimed": 0,
            "ok": 0,
            "failed": 0,
        }
        run = jobrun.get(connection, number)
        assert run is not None and run.state == "running" and run.handle_open
        assert run.handle == handle
        for side_effect in (network, lease, signal, event):
            side_effect.assert_not_called()
        assert exit_file.read_text(encoding="utf-8") == "0"


@pytest.mark.db
def test_moot_verification_waits_for_unblocked_takeover(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A veto is pending verification, not false proof or a spent attempt."""
    connection = job_store_connection
    parent = bind(connection, actor=jobapi.WORKER_ACTOR).put("todo")
    number = _detached_run(connection, parent.id, params={"todo_id": parent.id})
    exit_file = tmp_path / "session.exit"
    exit_file.write_text("0", encoding="utf-8")
    handle = {"worktree": str(tmp_path), "exit_file": str(exit_file), "completed": True}
    assert jobrun.handle_set(connection, number, OLD, handle)
    jobrun.holder_beat(connection, NEW)
    connection.commit()
    service_config.set_reserve(core_worker, NEW.host)
    git = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    pytest_run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    hold = Mock(return_value=nullcontext())
    monkeypatch.setattr(run_slice, "_git", git)
    monkeypatch.setattr(run_slice, "_run", pytest_run)
    monkeypatch.setattr(run_slice.admission, "hold", hold)

    def poll(ctx: Any, current: dict[str, Any]) -> bool:
        assert run_slice._read_exit(current) == 0 and current["completed"]
        if run_slice._tests_green_on_main(
            Path(current["worktree"]), ["tests/test_widget.py"], store=ctx.store
        ):
            ctx.set_status("succeeded")
            return True
        ctx.record_failure("an unproven moot must not spend an attempt under veto")
        return True

    monkeypatch.setattr(
        ssh_node, "get_job_type", lambda name: _spec(submit=Mock(), poll=poll)
    )
    for _ in range(2):
        assert ssh_node.run_ssh_node_pass(core_worker) == {
            "claimed": 0,
            "ok": 0,
            "failed": 0,
        }
        run = jobrun.get(connection, number)
        assert run is not None and run.state == "running" and run.handle_open
        assert run.handle == handle
        git.assert_not_called()
        hold.assert_not_called()
        pytest_run.assert_not_called()
        assert exit_file.read_text(encoding="utf-8") == "0"
    service_config.clear_reserve(core_worker, NEW.host)
    assert ssh_node.run_ssh_node_pass(core_worker) == {
        "claimed": 0,
        "ok": 1,
        "failed": 0,
    }
    pytest_run.assert_called_once()
    assert pytest_run.call_args.args[0][:3] == ["uv", "run", "pytest"]


@pytest.mark.db
@pytest.mark.parametrize("stop", ["operator", "deadline"])
def test_pass_drives_dead_holders_kill_and_deadline_behind_reserve(
    core_worker: Store,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    connection = job_store_connection
    parent = bind(connection, actor=jobapi.WORKER_ACTOR).put("todo")
    number = _detached_run(connection, parent.id)
    if stop == "operator":
        jobrun.data_put(connection, number, {"kill_requested": {"note": "stop"}})
    else:
        assert jobrun.deadline(
            connection, number, datetime(2000, 1, 1, tzinfo=UTC), OLD
        )
    jobrun.holder_beat(connection, NEW)
    connection.commit()
    service_config.set_reserve(core_worker, NEW.host)
    kill = Mock()
    spec = replace(
        _spec(
            submit=Mock(), poll=Mock(side_effect=AssertionError("kill takes priority"))
        ),
        kill=kill,
    )
    monkeypatch.setattr(ssh_node, "get_job_type", lambda name: spec)
    assert ssh_node.run_ssh_node_pass(core_worker) == {
        "claimed": 0,
        "ok": 1,
        "failed": 0,
    }
    kill.assert_called_once()
    run = jobrun.get(connection, number)
    assert run is not None and run.state == "failed" and run.claimed_by == NEW
    assert not run.handle_open
    assert run.data["swept_tag"] == (
        "killed-by-operator" if stop == "operator" else "wall-timeout"
    )


@pytest.mark.parametrize("executor", ["ssh_node", "job_inproc"])
def test_native_claim_wires_readoption_proof_only_for_detached_execution(
    monkeypatch: pytest.MonkeyPatch, executor: str
) -> None:
    """The native application claim passes the executor's identity proof to its guard."""
    connection = Mock()
    monkeypatch.setattr(common, "installed_job_types", lambda: [])
    monkeypatch.setattr(common, "_note_uninstalled_job_types", Mock())
    monkeypatch.setattr(common, "suspended_job_types", lambda: set())
    monkeypatch.setattr(common, "job_type_running_caps", lambda conn: {})
    monkeypatch.setattr(common, "executor_lane_limits", lambda *a, **kw: (None, {}))
    monkeypatch.setattr(common, "claim_class_rank_enabled", lambda: False)
    monkeypatch.setattr(common, "_running_by_type", lambda *a: {})
    monkeypatch.setattr(common, "_run_claim_policy", Mock())
    monkeypatch.setattr(jobrun, "runs", lambda *a, **kw: [])
    monkeypatch.setattr("precis.workers.run_state._holder", lambda: NEW)
    run = _run(
        id=100,
        executor="ssh_node",
        target_host=NEW.host,
        state="running",
        claimed_by=NEW,
        deadline=datetime.now(UTC) + LEASE,
        handle={"not_before": "later"},
        handle_open=True,
    )

    def claim_pass(conn: Any, **kwargs: Any) -> pass_runs.Passed:
        assert conn is connection
        proof = kwargs["readoptable"]
        if executor == "ssh_node":
            assert proof(run)
            assert proof(replace(run, target_host="cedar")) is None
            assert (
                proof(replace(run, deadline=datetime(2000, 1, 1, tzinfo=UTC))) is None
            )
            assert proof(replace(run, handle_open=False)) is None
        else:
            assert proof(run) is None
        return pass_runs.Passed([], [], 0, ())

    monkeypatch.setattr(pass_runs, "claim_for_pass", claim_pass)
    assert (
        common._claim_on_run(
            connection,
            executor=executor,
            limit=1,
            node=NEW.host,
            reserve_host_id=NEW.host,
            reclaim_stale_running=True,
        )
        == []
    )
