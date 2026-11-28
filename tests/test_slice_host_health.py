"""gr807900: host faults quarantine builders without spending todo attempts."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from precis.store import Store
from precis.workers import slice_host_health as health
from precis.workers.executors._common import claim_executor_jobs
from tests.test_claim_ordering import _advertise, _queue_job


def test_fault_window_and_host_isolation(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[dict[str, Any]] = []

    def alert(*args: Any, **kwargs: Any) -> None:
        alerts.append(kwargs)

    monkeypatch.setattr(health, "raise_alert", alert)
    now = datetime.now(UTC)
    health.record(store, "maple", "old fault", now=now - health.WINDOW)
    for i in range(health.FAILURES):
        with store.pool.connection() as conn:
            assert not health.blocked(conn, "maple", now=now)
        health.record(
            store, "maple", "[Errno 13] denied", now=now + timedelta(seconds=i)
        )
    with store.pool.connection() as conn:
        assert health.blocked(conn, "maple", now=now + timedelta(seconds=3))
        assert not health.blocked(conn, "birch", now=now)
        assert not health.blocked(
            conn, "maple", now=now + health.HOLD + timedelta(seconds=3)
        )
    health.record(store, "maple", "[Errno 28] full", now=now + timedelta(seconds=4))
    assert len(alerts) == 1
    assert "maple" in alerts[0]["title"]
    assert "Errno 13" in alerts[0]["detail"]


@pytest.mark.parametrize("role", ["code", "diagnose"])
def test_quarantined_host_cannot_claim_build_or_rescue(
    store: Store, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    monkeypatch.setattr(health, "raise_alert", lambda *args, **kwargs: None)
    for host in ("maple", "birch"):
        _advertise(store, host, {"builder": 1, "repo_checkout": 1, "git": 1})
    for _ in range(health.FAILURES):
        health.record(store, "maple", "[Errno 13] denied")
    job = _queue_job(
        store,
        executor="ssh_node",
        prio=5,
        job_type="run_slice",
        extra_meta={"params": {"task_class": role}},
    )
    with store.pool.connection() as conn:
        assert not claim_executor_jobs(
            conn, executor="ssh_node", limit=1, reserve_host_id="maple"
        )
        conn.rollback()
    with store.pool.connection() as conn:
        rows = claim_executor_jobs(
            conn, executor="ssh_node", limit=1, reserve_host_id="birch"
        )
        assert [row[0] for row in rows] == [job]
        conn.rollback()
