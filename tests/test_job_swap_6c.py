"""Operational reports and web job readers preserve their row shapes on runs."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest

from precis import jobapi, jobrun, secret_status
from precis.content import bind
from precis.reports import weekly
from precis.testing import jobrun as fixtures
from precis.testing.content import register_type, registry_rows
from precis.workers import health_digest as digest
from precis.workers import secret_check
from precis.workers.job_types import lane_health

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]
HOLDER = jobrun.Holder("maple", "reader-test", "first")
OTHER = jobrun.Holder("birch", "reader-test", "first")
NOW = datetime.now(UTC)
RECENT = NOW - timedelta(minutes=1)
OLD = NOW - timedelta(days=8)


def _make(
    conn: psycopg.Connection[Any],
    job_type: str,
    state: str = "queued",
    *,
    executor: str = "job_inproc",
    created_at: datetime = NOW - timedelta(minutes=10),
    finished_at: datetime = RECENT,
    started_at: datetime | None = None,
    claimed_at: datetime | None = None,
    parent: int | None = None,
    params: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    origin: str = "background",
    holder: jobrun.Holder = HOLDER,
    summary: str | None = None,
) -> jobapi.Run:
    number, created = jobrun.put(
        conn,
        job_type,
        executor,
        jobapi.WORKER_ACTOR,
        params=params,
        parent=parent,
        data=data,
        origin=origin,
    )
    assert created
    times: dict[str, Any] = {"created_at": created_at, "queued_at": created_at}
    if state != "queued":
        assert jobrun.take(conn, number, holder, timedelta(minutes=30)) is not None
        times["claimed_at"] = claimed_at or created_at + timedelta(seconds=30)
        times["started_at"] = started_at or created_at + timedelta(seconds=30)
        if state in jobapi.TERMINAL:
            assert jobrun.finish(conn, number, holder, state, summary=summary)
            times["finished_at"] = finished_at
        elif state == "yielded":
            assert jobrun.yield_run(conn, number, holder)
        elif state != "running":
            assert jobrun.wait(conn, number, holder, state)
    fixtures.seed_run_fields(conn, number, **times)
    run = jobapi.get(conn, number)
    assert run is not None and run.state == state
    return run


def _event(
    conn: psycopg.Connection[Any], run: jobapi.Run, name: str, text: str
) -> None:
    jobrun.event(conn, run.id, name, jobapi.WORKER_ACTOR, {"text": text})


def _store(conn: psycopg.Connection[Any]) -> Any:
    return SimpleNamespace(pool=SimpleNamespace(connection=lambda: nullcontext(conn)))


@pytest.fixture
def parents(job_store_connection: psycopg.Connection[Any]) -> list[int]:
    conn = job_store_connection
    if "todo" not in registry_rows(conn):
        register_type(conn, type="todo", code="td")
    content = bind(conn, actor=jobapi.WORKER_ACTOR)
    return [content.put("todo", title=f"Owner {i}").id for i in range(3)]


def test_digest_embed_counts_exclude_targeted_work(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    queued = _make(conn, "embed_batch")
    _make(conn, "embed_batch", "running", created_at=OLD)
    _make(conn, "embed_batch", "succeeded", created_at=OLD)
    _make(conn, "embed_batch", "failed")
    _make(conn, "embed_batch", "failed", created_at=OLD, finished_at=OLD)
    _make(conn, "embed_batch", "yielded")
    _make(conn, "other", "failed")
    for state in ("queued", "running", "succeeded", "failed"):
        _make(conn, "embed_batch", state, params={"memory_target": "target"})
    # Key presence, including JSON null, excludes a targeted embed.
    _make(conn, "embed_batch", params={"memory_target": None})

    assert digest._embed_mints_in_window(conn) == (3,)
    assert digest._queued_embed_jobs(conn) == (1, queued.created_at)
    assert digest._embed_job_status_counts(conn) == (1, 1, 1)


def test_digest_latest_error_uses_finish_order_and_latest_event(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    latest = _make(conn, "embed_batch", "failed", created_at=OLD)
    _event(conn, latest, "job.event", "first error")
    _event(conn, latest, "job.summary", "different kind")
    _event(conn, latest, "job.event", "latest error")
    older = _make(conn, "embed_batch", "failed", finished_at=NOW - timedelta(hours=1))
    _event(conn, older, "job.event", "older finish, newer event")
    for job_type, params, finished in (
        ("embed_batch", {"memory_target": "target"}, RECENT),
        ("other", {}, RECENT),
        ("embed_batch", {}, OLD),
    ):
        run = _make(conn, job_type, "failed", params=params, finished_at=finished)
        _event(conn, run, "job.event", "excluded")
    assert digest._latest_embed_error(conn) == ("latest error",)

    missing = _make(conn, "embed_batch", "failed", finished_at=NOW)
    _event(conn, missing, "job.summary", "no event")
    assert digest._latest_embed_error(conn) == (None,)


def test_digest_card_agent_and_garden_reads(
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    monkeypatch.setattr(
        digest,
        "datetime",
        SimpleNamespace(now=lambda tz: NOW, resolution=datetime.resolution),
    )
    assert digest._last_card_forge_success(conn) == (None,)
    assert digest._agent_completion_counts(conn) == (0, 0)
    assert digest._latest_garden_run(conn) is None
    card = _make(conn, "card_forge", "succeeded")
    _make(conn, "card_forge", "succeeded", finished_at=OLD)
    _make(conn, "card_forge", "failed", finished_at=NOW)
    _make(conn, "other", "succeeded", finished_at=NOW)
    assert digest._last_card_forge_success(conn) == (card.finished_at,)
    for state in ("succeeded", "failed", "failed"):
        _make(conn, "agent_test", state, executor="claude_inproc")
    _make(conn, "agent_test", "succeeded", executor="claude_inproc", finished_at=OLD)
    _make(
        conn,
        "agent_test",
        "succeeded",
        executor="claude_inproc",
        finished_at=NOW - timedelta(hours=6),
    )
    _make(conn, "agent_test", "running", executor="claude_inproc")
    _make(conn, "agent_test", "succeeded")
    assert digest._agent_completion_counts(conn) == (1, 2)
    _make(conn, "graph_garden", "succeeded")
    garden = _make(conn, "graph_garden", "running")
    _make(conn, "other", "running")
    assert digest._latest_garden_run(conn) == (garden.id, garden.created_at, "running")


def test_empty_embed_reads(job_store_connection: psycopg.Connection[Any]) -> None:
    conn = job_store_connection
    assert digest._embed_mints_in_window(conn) == (0,)
    assert digest._queued_embed_jobs(conn) == (0, None)
    assert digest._embed_job_status_counts(conn) == (0, 0, 0)
    assert digest._latest_embed_error(conn) is None


def test_weekly_job_window_is_half_open(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    lo, hi = NOW - timedelta(days=7), NOW
    _make(conn, "simulation_test", "succeeded", created_at=lo)
    _make(conn, "simulation_test", "succeeded")
    _make(conn, "infrastructure_test", "failed")
    _make(conn, "simulation_test", "succeeded", created_at=OLD)
    _make(conn, "simulation_test", "failed", created_at=hi)
    assert weekly._job_counts(conn, "", ["simulation_test"], lo, hi) == [
        ("infrastructure", "infrastructure_test", "failed", 1),
        ("simulation", "simulation_test", "succeeded", 2),
    ]


def test_weekly_release_and_land_windows_use_finish_time(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    lo, hi = NOW - timedelta(days=7), NOW
    assert weekly._land_success(conn, "", lo, hi) == [(0, 0, Decimal(0))]
    cut = _make(
        conn,
        "release_cut",
        "succeeded",
        created_at=OLD,
        finished_at=lo,
        data={"release_cut": {"rN": 4, "sha": "cut"}},
    )
    confirm = _make(
        conn,
        "release_confirm",
        "succeeded",
        data={"release_confirm": {"rN": "r4", "sha": "confirmed"}},
    )
    for job_type in ("release_cut", "release_confirm"):
        _make(conn, job_type, "succeeded", finished_at=hi)
        _make(conn, job_type, "succeeded", finished_at=OLD)
        _make(conn, job_type, "failed")
    _make(conn, "other", "succeeded")
    assert weekly._releases(conn, "", lo, hi) == [
        (cut.id, "release_cut", "4", "cut", lo),
        (confirm.id, "release_confirm", "r4", "confirmed", confirm.finished_at),
    ]
    for state in jobapi.TERMINAL:
        _make(conn, "land_slice", state, created_at=OLD, finished_at=lo)
    _make(conn, "land_slice", "succeeded", finished_at=hi)
    _make(conn, "land_slice", "succeeded", finished_at=OLD)
    _make(conn, "land_slice", "running")
    assert weekly._land_success(conn, "", lo, hi) == [(1, 4, Decimal("25.00"))]
    # PostgreSQL numeric round breaks a half-cent tie away from zero.
    for _ in range(28):
        _make(conn, "land_slice", "failed")
    assert weekly._land_success(conn, "", lo, hi) == [(1, 32, Decimal("3.13"))]


def test_weekly_release_missing_metadata_stays_null(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    run = _make(conn, "release_cut", "succeeded")
    assert weekly._releases(conn, "", OLD, NOW) == [
        (run.id, run.job_type, None, None, run.finished_at)
    ]


def test_secret_last_success(job_store_connection: psycopg.Connection[Any]) -> None:
    conn = job_store_connection
    store = _store(conn)
    assert secret_status.last_succeeded_job(store, ()) is None
    assert secret_status.last_succeeded_job(store, ("secret_test",)) is None
    _make(conn, "secret_test", "succeeded", finished_at=OLD)
    latest = _make(conn, "secret_other", "succeeded", created_at=OLD)
    _make(conn, "secret_test", "failed", finished_at=NOW)
    _make(conn, "unrelated", "succeeded", finished_at=NOW)
    assert secret_status.last_succeeded_job(store, ("secret_test", "secret_other")) == (
        latest.id,
        latest.finished_at,
    )


@pytest.mark.parametrize("module", [secret_check, lane_health])
@pytest.mark.parametrize("state", ["queued", "running", "yielded", "waiting_time"])
def test_freshness_accepts_only_fresh_live_jobs(
    job_store_connection: psycopg.Connection[Any],
    module: Any,
    state: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    monkeypatch.setattr(
        module,
        "datetime",
        SimpleNamespace(now=lambda tz: NOW, resolution=datetime.resolution),
    )
    job_type = (
        secret_check.STATUS_JOB_TYPE if module is secret_check else lane_health.NAME
    )
    reader = (
        secret_check._pending_fresh_status_job
        if module is secret_check
        else lane_health._pending_fresh_health_job
    )
    assert reader(conn) is False
    _make(conn, job_type, "succeeded")
    _make(conn, job_type, "failed")
    _make(conn, job_type, "queued", created_at=OLD)
    _make(
        conn,
        job_type,
        state,
        created_at=NOW - timedelta(seconds=module._PENDING_FRESH_S),
    )
    _make(conn, "unrelated", state)
    assert reader(conn) is False
    _make(conn, job_type, state)
    assert reader(conn) is True


def test_status_lanes_and_chunk_heads(
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis_web.routes import status

    conn = job_store_connection
    running = _make(
        conn, "reader_test", "running", data={"progress": "working", "title": "Relax"}
    )
    earlier = _make(conn, "reader_test", "running", claimed_at=OLD)
    queued = _make(conn, "reader_test", created_at=OLD, params={"mode": "small"})
    yielded = _make(conn, "reader_test", "yielded", created_at=OLD - timedelta(days=1))
    _make(conn, "reader_test", "waiting_time")
    terminal = _make(conn, "reader_test", "succeeded", created_at=OLD)
    _make(conn, "reader_test", "failed", finished_at=OLD)
    _make(conn, "reader_test", "cancelled", finished_at=OLD)
    _make(conn, "reader_test", "timed-out", finished_at=OLD)
    monkeypatch.setattr(status, "_NOW_RECENT_TERMINAL_LIMIT", 1)

    running_rows = status._running_job_rows(conn)
    assert [row[0] for row in running_rows] == [running.id, earlier.id]
    assert running_rows[0] == (
        running.id,
        "Relax",
        {
            **jobapi.run_meta(running),
            "lease_host": HOLDER.host,
            "lease_until": running.lease_until.isoformat()
            if running.lease_until
            else None,
        },
        running.claimed_at,
    )
    queued_rows = status._queued_job_rows(conn)
    assert [row[0] for row in queued_rows] == [yielded.id, queued.id]
    assert queued_rows[1] == (
        queued.id,
        "reader_test",
        {**jobapi.run_meta(queued), "lease_host": None, "lease_until": None},
        queued.created_at,
    )
    assert status._terminal_job_rows(conn) == [
        (terminal.id, "reader_test", "succeeded", terminal.finished_at)
    ]

    _event(conn, running, "job.event", "old event")
    _event(conn, running, "job.summary", "old summary")
    _event(conn, running, "job.summary", "new summary")
    _event(conn, running, "job.event", "new event")
    _event(conn, running, "job.result", "different kind")
    _event(conn, queued, "job.event", "queue event")
    _event(conn, terminal, "job.summary", "excluded terminal")
    assert status._job_chunk_heads(conn, [running.id, queued.id, yielded.id]) == sorted(
        [
            (running.id, "job_event", "new event"),
            (running.id, "job_summary", "new summary"),
            (queued.id, "job_event", "queue event"),
        ]
    )
    assert status._job_chunk_heads(conn, []) == []


def test_queue_wait_percentiles_and_host_filter(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    from precis_web.routes import factory

    conn = job_store_connection
    for seconds, holder in ((10, HOLDER), (20, HOLDER), (50, OTHER)):
        _make(
            conn,
            "reader_test",
            "succeeded",
            origin="human",
            holder=holder,
            started_at=NOW - timedelta(minutes=10) + timedelta(seconds=seconds),
        )
    _make(conn, "reader_test", "running", origin="agent")
    _make(conn, "reader_test", "running", origin="human", created_at=OLD)
    _make(conn, "reader_test", "queued", origin="human")
    _make(conn, "reader_test", "running", origin="human", started_at=OLD)
    rows = {
        row[0]: row[1:] for row in factory._queue_wait_rows(conn, factory._ALL, (), "")
    }
    assert rows["human"] == pytest.approx((3, 20, 47, 50))
    assert rows["agent"] == pytest.approx((1, 30, 30, 30))
    host_rows = factory._queue_wait_rows(conn, HOLDER.host, (HOLDER.host,), "")
    human = next(row for row in host_rows if row[0] == "human")
    assert human[1:] == pytest.approx((2, 15, 19.5, 20))
    assert factory._queue_wait_rows(conn, "absent", ("absent",), "") == []


def test_context_capture_orders_by_capture_time_and_keeps_null_last(
    job_store_connection: psycopg.Connection[Any],
) -> None:
    from precis_web import env_context

    conn = job_store_connection
    assert env_context._last_context_capture(conn, "plan_tick") is None
    blocks = [{"id": "task", "layer": "task", "text": "context"}]
    captured = _make(
        conn,
        "plan_tick",
        created_at=OLD,
        data={"assembled_context": blocks, "assembled_context_at": NOW.isoformat()},
    )
    _make(conn, "plan_tick", data={"assembled_context": []})
    _make(
        conn,
        "plan_tick",
        data={"assembled_context": [], "assembled_context_at": OLD.isoformat()},
    )
    _make(conn, "plan_tick")
    _make(
        conn,
        "other",
        data={"assembled_context": blocks, "assembled_context_at": NOW.isoformat()},
    )
    assert env_context._last_context_capture(conn, "plan_tick") == (
        captured.id,
        jobapi.run_meta(captured),
    )
    panel = env_context._last_real_job(_store(conn), job_type="plan_tick")
    assert panel is not None
    assert panel.handle == f"job:{captured.id}"
    assert panel.captured_at == NOW.isoformat()
    assert [(block.id, block.layer, block.text) for block in panel.blocks] == [
        ("task", "task", "context")
    ]


def test_release_pass_rows_use_parent_and_latest_state_time(
    job_store_connection: psycopg.Connection[Any],
    parents: list[int],
) -> None:
    from precis_web import release_passes

    conn = job_store_connection
    cut = {"rN": "r4", "sha": "cut"}
    poll = {"sha": "cut", "verdict": "passed"}
    queued = _make(conn, "release_cut", parent=parents[0], data={"release_cut": cut})
    running = _make(
        conn,
        "ci_verdict_poll",
        "running",
        parent=parents[1],
        data={"ci_verdict_poll": poll},
    )
    finished = _make(
        conn, "release_cut", "succeeded", parent=parents[0], data={"release_cut": cut}
    )
    _make(conn, "release_cut", parent=parents[2], data={"release_cut": cut})
    _make(conn, "release_cut", parent=parents[0])
    assert release_passes._release_pass_jobs(conn, parents[:2]) == [
        (queued.id, parents[0], queued.queued_at, cut, None),
        (running.id, parents[1], running.claimed_at, None, poll),
        (finished.id, parents[0], finished.finished_at, cut, None),
    ]
    assert release_passes._release_pass_jobs(conn, []) == []


def test_pathway_runs_are_the_seed_runs_minted_for_the_pathway(
    job_store_connection: psycopg.Connection[Any],
    parents: list[int],
) -> None:
    from precis_web.routes import refs

    conn = job_store_connection
    pathway = parents[0]
    runs = [
        _make(
            conn,
            "autocatpath_seed",
            "succeeded",
            params={"seed": i, "pathway_ref_id": pathway},
            summary=f"Final {i}",
        )
        for i in range(12)
    ]
    _event(conn, runs[-1], "job.summary", "older summary")
    _event(conn, runs[-1], "job.summary", "latest summary")
    _event(conn, runs[-1], "job.event", "other kind")
    _make(conn, "autocatpath_seed", params={"pathway_ref_id": parents[1]})
    _make(conn, "autocatpath_seed")
    _make(conn, "autocatpath_aggregate", params={"pathway_ref_id": pathway})
    rows = refs._pathway_run_job_rows(conn, pathway)
    assert [row[0] for row in rows] == [run.id for run in reversed(runs[-10:])]
    for row, i in zip(rows, range(11, 1, -1), strict=True):
        assert row == (
            runs[i].id,
            "autocatpath_seed",
            str(i),
            HOLDER.host,
            str(jobapi.run_meta(runs[i])["wall_s"]),
            "succeeded",
            "latest summary" if i == 11 else f"Final {i}",
        )
    assert refs._pathway_run_job_rows(conn, parents[2]) == []


def test_structure_pending_and_named_runs(
    job_store_connection: psycopg.Connection[Any],
    parents: list[int],
) -> None:
    from precis_web.routes import structure

    conn = job_store_connection
    owner = parents[0]
    pending = [
        _make(conn, "struct_relax", state, parent=owner, params={"fidelity": "fast"})
        for state in ("queued", "running", "failed")
    ]
    _make(conn, "struct_relax", "succeeded", parent=owner)
    _make(conn, "struct_relax", parent=parents[1])
    _make(conn, "other", parent=owner)
    assert structure._pending_job_rows(conn, owner) == [
        (run.id, jobapi.run_meta(run), run.state, run.created_at)
        for run in reversed(pending)
    ]
    assert structure._pending_job_rows(conn, parents[2]) == []
    assert structure._structure_run_job(conn, owner, 42) is None
    numeric = _make(conn, "struct_relax", parent=owner, data={"struct_run_id": 42})
    assert structure._structure_run_job(conn, owner, 42) == (numeric.id, "queued")
    text = _make(
        conn, "struct_relax", "running", parent=owner, data={"struct_run_id": "42"}
    )
    _make(conn, "struct_relax", parent=owner, data={"struct_run_id": 43})
    _make(conn, "struct_relax", parent=parents[1], data={"struct_run_id": 42})
    assert structure._structure_run_job(conn, owner, 42) == (text.id, "running")


def test_switch_off_retains_legacy_reads(
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The switch changes each read independently; old tuple objects pass through."""
    from precis_web import env_context, release_passes
    from precis_web.routes import factory, refs, status, structure

    conn = job_store_connection
    monkeypatch.delenv("PRECIS_JOB_RUN")
    sentinel = (object(),)
    cases = [
        (
            digest.jobrow_history,
            "embed_mints_in_window",
            lambda: digest._embed_mints_in_window(conn),
        ),
        (
            digest.jobrow_history,
            "queued_embed_jobs",
            lambda: digest._queued_embed_jobs(conn),
        ),
        (
            digest.jobrow_history,
            "embed_job_status_counts",
            lambda: digest._embed_job_status_counts(conn),
        ),
        (
            digest.jobrow_history,
            "latest_embed_error",
            lambda: digest._latest_embed_error(conn),
        ),
        (
            digest.jobrow_history,
            "last_card_forge_success",
            lambda: digest._last_card_forge_success(conn),
        ),
        (
            digest.jobrow_history,
            "agent_completion_counts",
            lambda: digest._agent_completion_counts(conn),
        ),
        (
            digest.jobrow_history,
            "latest_garden_run",
            lambda: digest._latest_garden_run(conn),
        ),
        (
            weekly.job_history_outside,
            "weekly_job_counts",
            lambda: weekly._job_counts(conn, "", [], OLD, NOW),
        ),
        (
            weekly.job_history_outside,
            "weekly_releases",
            lambda: weekly._releases(conn, "", OLD, NOW),
        ),
        (
            weekly.job_history_outside,
            "weekly_land_success",
            lambda: weekly._land_success(conn, "", OLD, NOW),
        ),
        (
            status.job_live_outside,
            "status_running_jobs",
            lambda: status._running_job_rows(conn),
        ),
        (
            status.job_live_outside,
            "status_queued_jobs",
            lambda: status._queued_job_rows(conn),
        ),
        (
            status.job_live_outside,
            "status_recent_terminal_jobs",
            lambda: status._terminal_job_rows(conn),
        ),
        (
            status.job_live_outside,
            "status_job_chunk_heads",
            lambda: status._job_chunk_heads(conn, [1]),
        ),
        (
            factory.job_history_outside,
            "queue_wait_by_class",
            lambda: factory._queue_wait_rows(conn, factory._ALL, (), ""),
        ),
        (
            env_context.job_history_outside,
            "last_context_capture",
            lambda: env_context._last_context_capture(conn, "plan_tick"),
        ),
        (
            release_passes.job_history_outside,
            "release_pass_jobs",
            lambda: release_passes._release_pass_jobs(conn, [1]),
        ),
        (
            refs.job_history_outside,
            "pathway_run_jobs",
            lambda: refs._pathway_run_job_rows(conn, 1),
        ),
        (
            structure.job_live_outside,
            "pending_structure_jobs",
            lambda: structure._pending_job_rows(conn, 1),
        ),
        (
            structure.job_history_outside,
            "structure_run_job",
            lambda: structure._structure_run_job(conn, 1, 42),
        ),
    ]
    for module, name, read in cases:
        legacy = Mock(return_value=sentinel)
        monkeypatch.setattr(module, name, legacy)
        assert read() is sentinel
        legacy.assert_called_once()
    for module, name, fresh_read in (
        (
            secret_check.jobrow_live,
            "fresh_status_job",
            secret_check._pending_fresh_status_job,
        ),
        (
            lane_health.jobrow_live,
            "fresh_health_job",
            lane_health._pending_fresh_health_job,
        ),
    ):
        legacy = Mock(return_value=(1,))
        monkeypatch.setattr(module, name, legacy)
        assert fresh_read(conn) is True
        legacy.assert_called_once()
    legacy = Mock(return_value=(123, RECENT))
    monkeypatch.setattr(
        secret_status.job_history_outside, "last_succeeded_secret_job", legacy
    )
    assert secret_status.last_succeeded_job(_store(conn), ("secret_test",)) == (
        123,
        RECENT,
    )
    legacy.assert_called_once()
