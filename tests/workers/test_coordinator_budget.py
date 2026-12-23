"""Coordinator pass budgets and just-in-time claims on the test DB (gr551639)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from precis import jobrun
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.workers import job_types
from precis.workers.executors import _context, coordinator
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._yield import Done, WakeWhen, Yield
from precis.workers.job_types import JobTypeSpec
from precis.workers.wake_runner import run_wake_pass
from tests.test_job_swap_2 import worker_setup  # noqa: F401

job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled
pytestmark = pytest.mark.usefixtures("job_run_enabled", "worker_setup")


def _job(store: Store, *, steps: int = 1) -> int:
    with store.tx() as conn:
        return jobrun.put(
            conn,
            "coordinator_budget_test",
            "coordinator",
            "worker",
            params={"steps": steps},
        )[0]


def _snapshot(store: Store, ids: list[int]) -> dict[int, tuple[str, dict[str, Any]]]:
    with store.pool.connection() as conn:
        rows = jobrun.runs(conn, jobrun.Where(ids=ids))
        snapshot = {}
        for run in rows:
            if run.state == "queued":
                assert run.claimed_by is None and run.reserved is None
                if run.claim_generation == 0:
                    assert run.started_at is None
            if run.state == "waiting_time":
                assert "deadline" not in run.wake
            if run.state != "running":
                assert run.lease_until is None
            snapshot[run.id] = (run.state, run.data or {})
        return snapshot


@pytest.fixture
def pass_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]
    monkeypatch.setenv("PRECIS_COORDINATOR_PASS_BUDGET_S", "5")
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(coordinator, "time", clock)
    monkeypatch.setattr(_context, "time", clock)
    monkeypatch.setattr(coordinator, "_LeaseKeepalive", lambda *a: nullcontext())
    return now


def _dispatch_stub(
    monkeypatch: pytest.MonkeyPatch,
    dispatch: Callable[[DispatchContext, JobTypeSpec], Done | Yield],
) -> None:
    spec = JobTypeSpec(
        name="coordinator_budget_test",
        params_schema={"type": "object"},
        compatible_executors=frozenset({"coordinator"}),
        requires=frozenset(),
        description="Test coordinator slices",
        run=lambda **kw: None,
        dispatch=dispatch,
    )
    monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)


def test_budget_stops_after_crossing_slice_without_claiming_waiters(
    store: Store, monkeypatch: pytest.MonkeyPatch, pass_clock: list[float]
) -> None:
    """A 5s pass finishes three 2s slices, never pre-starts the next three."""
    ids = [_job(store) for _ in range(6)]
    ran: list[int] = []
    deadlines: list[float | None] = []

    def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> Done:
        snapshot = _snapshot(store, ids)
        assert [rid for rid, (s, _) in snapshot.items() if s == "running"] == [
            ctx.ref_id
        ]
        for rid in ids:
            if rid not in ran and rid != ctx.ref_id:
                status, meta = snapshot[rid]
                assert status == "queued"
        ran.append(ctx.ref_id)
        deadlines.append(ctx.pass_deadline)
        pass_clock[0] += 2
        return Done(summary="slice finished")

    _dispatch_stub(monkeypatch, dispatch)
    out = coordinator.run_coordinator_pass(store, limit=6)

    assert out == {"claimed": 3, "ok": 3, "failed": 0}
    assert ran == ids[:3]
    assert deadlines == [5.0] * 3
    assert pass_clock[0] == 6.0
    snapshot = _snapshot(store, ids)
    assert [snapshot[rid][0] for rid in ids] == ["succeeded"] * 3 + ["queued"] * 3

    out = coordinator.run_coordinator_pass(store, limit=6)

    assert out == {"claimed": 3, "ok": 3, "failed": 0}
    assert ran == ids
    assert deadlines == [5.0] * 3 + [11.0] * 3
    assert all(s == "succeeded" for s, _ in _snapshot(store, ids).values())


def test_budget_checkpoint_resumes_after_wake_without_repeating_units(
    store: Store, monkeypatch: pytest.MonkeyPatch, pass_clock: list[float]
) -> None:
    """Complete each unit's writes before yielding; resume the persisted cursor."""
    long_job = _job(store, steps=5)
    next_job = _job(store)
    ids = [long_job, next_job]
    starts: list[tuple[int, int]] = []
    units: list[tuple[int, int]] = []

    def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> Done | Yield:
        snapshot = _snapshot(store, ids)
        assert sum(s == "running" for s, _ in snapshot.values()) == 1
        idx = ctx.meta.get("coordinator_state", {}).get("idx", 0)
        starts.append((ctx.ref_id, idx))
        while idx < ctx.meta["params"]["steps"]:
            if ctx.budget_exhausted():
                return Yield(
                    state={"idx": idx},
                    wake_when=WakeWhen("at_time", {"ts": 0}),
                )
            pass_clock[0] += 2
            units.append((ctx.ref_id, idx))
            ctx.append_chunk("job_event", f"finished unit {idx}")
            idx += 1
        return Done(summary="all units finished", summary_meta={"finished": idx})

    _dispatch_stub(monkeypatch, dispatch)
    out = coordinator.run_coordinator_pass(store)

    assert out == {"claimed": 1, "ok": 1, "failed": 0}
    assert pass_clock[0] == 6.0
    snapshot = _snapshot(store, ids)
    assert snapshot[long_job][0] == "waiting_time"
    assert snapshot[long_job][1]["coordinator_state"] == {"idx": 3}
    assert snapshot[next_job][0] == "queued"

    assert run_wake_pass(store)["ok"] == 1
    assert _snapshot(store, ids)[long_job][0] == "queued"
    out = coordinator.run_coordinator_pass(store)

    assert out == {"claimed": 2, "ok": 2, "failed": 0}
    assert starts == [(long_job, 0), (next_job, 0), (long_job, 3)]
    assert [idx for rid, idx in units if rid == long_job] == list(range(5))
    snapshot = _snapshot(store, ids)
    assert all(s == "succeeded" for s, _ in snapshot.values())
    assert snapshot[long_job][1]["finished"] == 5
    with store.pool.connection() as conn:
        events = jobrun.history(conn, [long_job], names=["job.event"])
    assert [
        c.payload["text"]
        for c in events
        if c.payload["text"].startswith("finished unit ")
    ] == [f"finished unit {idx}" for idx in range(5)]
