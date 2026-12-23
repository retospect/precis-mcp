"""A worker without the job pass must never judge native holds from legacy rows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from precis import jobapi, jobrun
from precis.testing import jobrun as fixtures
from precis.workers import admission, services
from precis.workers import heartbeat as hb
from tests.test_admission_census import _mint_hold, _stub_census_io

pytestmark = pytest.mark.db

job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled

HOST = "census-native-1"
PAST = datetime(2000, 1, 1, tzinfo=UTC)
LEASE = timedelta(minutes=5)
#: Passes cli/worker.py refuses to start without PRECIS_JOB_RUN=1.
GATED = {"job_inproc", "job_coordinator", "job_ssh_node", "sweeper", "wake_runner"}
#: Every legacy selector jobapi routes to when the switch is absent.
LEGACY_READS = (
    "get",
    "hold",
    "try_hold",
    "runs",
    "pick",
    "count",
    "history",
    "footprints",
)


@pytest.fixture
def idle_installed(monkeypatch: pytest.MonkeyPatch) -> services.Selection:
    """An installed worker whose explicit service list is empty."""
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "")
    selection = services.selected()
    assert selection is not None
    assert selection.passes == {"heartbeat"} and not selection.jobs
    assert not selection.passes & GATED  # the boot gate never asks for the switch
    return selection


@pytest.fixture
def refs_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each legacy job read while still executing it against PostgreSQL."""
    seen: list[str] = []

    def spy(owner: Any, name: str, label: str) -> None:
        real = getattr(owner, name)

        def recorded(*args: Any, **kwargs: Any) -> Any:
            seen.append(label)
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, recorded)

    for name in LEGACY_READS:
        spy(jobapi.jobrows_names, name, f"jobrows.{name}")
    return seen


def _native_running(conn: Any) -> jobrun.Run:
    fixtures.seed_actor(conn, "writer")
    fixtures.seed_actor(conn, jobapi.WORKER_ACTOR)
    number, created = jobrun.put(conn, "fake", "ssh_node", "writer", due_at=PAST)
    assert created
    taken = jobrun.take(conn, number, jobrun.Holder(HOST, "worker", "boot-1"), LEASE)
    assert taken is not None and taken.state == "running"
    return taken


def _held(store: Any, holder: str) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM resource_slot_holds WHERE holder = %s", (holder,)
        ).fetchone()
    return int(row[0])


@pytest.mark.usefixtures("job_run_enabled", "idle_installed")
@pytest.mark.parametrize("enabled", [False, True])
def test_idle_beat_does_not_release_a_running_jobs_hold(
    store, job_store_connection, monkeypatch, refs_reads, enabled
) -> None:
    conn = job_store_connection
    run = _native_running(conn)
    (gone,) = conn.execute(
        "SELECT coalesce(max(id), 0) + 1000000 FROM job.run"
    ).fetchone()
    conn.commit()
    live_holder = admission.job_holder(run.id)
    gone_holder = admission.job_holder(int(gone))
    _mint_hold(store, HOST, 2048, live_holder)
    _mint_hold(store, HOST, 1024, gone_holder)

    if not enabled:
        monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    assert jobapi.on_run() is enabled
    monkeypatch.setattr(hb, "_last_beat_monotonic", None)
    _stub_census_io(monkeypatch)
    result = hb.run_heartbeat_pass(store, host=HOST)

    assert (result.claimed, result.ok, result.failed) == (1, 1, 0)
    assert _held(store, live_holder) == 1
    assert _held(store, gone_holder) == int(not enabled)
    assert refs_reads == []
    meta = hb._admission_census(store, HOST)
    assert meta["admitted_mem_mb"] == (2048 if enabled else 3072)
    assert meta["unadmitted"] == []
    assert refs_reads == []
