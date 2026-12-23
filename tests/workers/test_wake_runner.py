"""Exercise native wake and recovery passes on a disposable queue."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from precis import jobrun
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.workers import state_runs, sweeper, wake_runner
from precis.workers.executors import _common as common
from precis.workers.executors import coordinator

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection


def test_wake_runner_status_vocabulary_matches_coordinator() -> None:
    """Both modules pin the same STATUS:waiting_* values.

    Drift between them would mean the coordinator sets a
    STATUS the wake_runner doesn't look for — paused jobs would
    never resume.
    """
    assert wake_runner._WAITING_CHILDREN == coordinator._WAITING_CHILDREN
    assert wake_runner._WAITING_TIME == coordinator._WAITING_TIME
    assert wake_runner._WAITING_ASK_USER == coordinator._WAITING_ASK_USER
    assert wake_runner._WAITING_MANUAL_KICK == coordinator._WAITING_MANUAL_KICK


def test_pass_entry_point_signature() -> None:
    """``run_wake_pass`` matches the RefPass-adapter contract."""
    sig = inspect.signature(wake_runner.run_wake_pass)
    assert list(sig.parameters)[0] == "store"
    assert "limit" in sig.parameters


def test_runner_adapter_returns_batch_result() -> None:
    """``wake_pass_for_runner`` wraps ``run_wake_pass`` so the
    CLI worker can register it directly as a RefPass."""
    sig = inspect.signature(wake_runner.wake_pass_for_runner)
    assert list(sig.parameters) == ["store", "batch_size"]


def test_wake_budget_goes_to_installed_types(
    store: Store,
    job_run_enabled: None,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common, "installed_job_types", lambda: ["current"])
    conn = job_store_connection
    ids = []
    past = datetime.now(UTC) - timedelta(hours=1)
    for job_type in ("archived", "current"):
        number, _ = jobrun.put(conn, job_type, "coordinator", "worker", due_at=past)
        ids.append(number)
        held = jobrun.take(
            conn, number, jobrun.Holder("h", "p", "b"), timedelta(minutes=5)
        )
        assert held and state_runs.park(
            conn,
            number,
            held.claim,
            "waiting_time",
            wake={"kind": "at_time"},
            due_at=past,
        )
    conn.commit()
    assert wake_runner.run_wake_pass(store, limit=1) == {
        "claimed": 1,
        "ok": 1,
        "failed": 0,
    }
    assert [
        r.state for r in jobrun.runs(conn, jobrun.Where(ids=ids), order="oldest")
    ] == ["waiting_time", "queued"]


def test_reap_budget_goes_to_installed_types(
    store: Store,
    job_run_enabled: None,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common, "installed_job_types", lambda: ["current"])
    monkeypatch.setattr(sweeper, "silent_hosts", lambda *_: {"gone"})
    conn = job_store_connection
    ids = [
        jobrun.put(conn, kind, "ssh_node", "worker", target_host="gone")[0]
        for kind in ("archived", "current")
    ]
    conn.commit()
    stale = sweeper._enumerate_dead_node_queued(store, 0, limit=1)
    assert [o.ref_id for o in stale] == [ids[1]]
    monkeypatch.setattr(common, "installed_job_types", lambda: [])
    assert not sweeper._transition_dead_node_queued_to_failed(store, stale[0], 0)
    assert all(r.state == "queued" for r in jobrun.runs(conn, jobrun.Where(ids=ids)))


def test_native_sweeper_leaves_legacy_artifacts_alone(
    store: Store, job_run_enabled: None
) -> None:
    """A retained worker must not delete the data of retired passes."""
    from precis.store import ChunkInsert
    from precis.testing.content import seed_archived_derivations

    record = store.insert_ref(kind="paper", slug="frozen-paper", title="Archived paper")
    piece = store.chunks.insert_chunks(
        record.id, [ChunkInsert(ord=0, text="Archived text")]
    )[0]

    def snapshot() -> list[tuple[Any, ...]]:
        with store.pool.connection() as conn:
            return conn.execute(
                "SELECT c.artifact, c.attempts, e.status,e.last_error,s.status,s.last_error "
                "FROM chunk_claims c JOIN chunk_embeddings e USING (chunk_id) "
                "JOIN chunk_summaries s USING (chunk_id) WHERE c.chunk_id=%s ORDER BY c.artifact",
                (piece.id,),
            ).fetchall()

    with store.tx() as conn:
        seed_archived_derivations(conn, piece.id, record.id)
    before = snapshot()
    assert len(before) == 2
    assert sweeper.run_sweeper_pass(store).failed == 0
    assert snapshot() == before


def test_foreign_provider_still_proves_the_process_is_alive(
    store: Store,
    job_run_enabled: None,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy process may have a provider this sweeper does not have."""
    conn = job_store_connection
    monkeypatch.setattr(common, "installed_job_types", lambda: ["current"])
    sighting = sweeper._LaneSighting(
        datetime.now(UTC) - timedelta(days=1), "busy", True
    )
    monkeypatch.setattr(sweeper, "_lane_sighting", lambda *_: sighting)
    busy, _ = jobrun.put(conn, "elsewhere", "ssh_node", "worker", target_host="node")
    pinned, _ = jobrun.put(conn, "current", "ssh_node", "worker", target_host="node")
    assert jobrun.take(
        conn, busy, jobrun.Holder("node", "busy", "epoch"), timedelta(minutes=5)
    )
    fixtures.seed_run_fields(conn, pinned, created_at=sighting.last_seen)
    conn.commit()
    assert sweeper._off_lane_since(conn, "node", "ssh_node", 60) is None
    assert sweeper._reap_off_lane_pinned(store, limit=1) == 0
    assert {
        r.id: r.state for r in jobrun.runs(conn, jobrun.Where(ids=[busy, pinned]))
    } == {busy: "running", pinned: "queued"}


@pytest.mark.parametrize(
    "bad", ["malformed", {"child_job_ids": [True]}, {"child_job_ids": [2**100]}]
)
def test_bad_deadline_wake_does_not_block_its_neighbor(
    store: Store,
    job_run_enabled: None,
    job_store_connection: psycopg.Connection[Any],
    bad: Any,
) -> None:
    conn = job_store_connection
    child, _ = jobrun.put(conn, "child", "job_inproc", "worker")
    waiters = []
    for payload in (bad, {"child_job_ids": [child]}):
        n, _ = jobrun.put(conn, "timer", "coordinator", "worker")
        held = jobrun.take(conn, n, jobrun.Holder("h", "p", "b"), timedelta(minutes=5))
        assert held and state_runs.park(
            conn, n, held.claim, "waiting_children", wake={"kind": "children_done"}
        )
        fixtures.seed_run_fields(
            conn, n, wake={"kind": "children_done", "payload": payload, "deadline": 1}
        )
        waiters.append(n)
    conn.commit()
    assert wake_runner.run_wake_pass(store) == {"claimed": 1, "ok": 1, "failed": 0}
    assert [
        r.state for r in jobrun.runs(conn, jobrun.Where(ids=waiters), order="oldest")
    ] == ["waiting_children", "queued"]
