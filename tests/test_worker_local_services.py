from __future__ import annotations

import asyncio
import subprocess
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from precis.store import Store
from precis.workers import local_services as services
from precis.workers.admission import Footprint


def _spec(probe: Callable[[], Awaitable[None]]) -> services.LocalService:
    return services.LocalService(
        "test-service", ["service"], {}, Footprint(mem_mb=100), probe, 120, 0
    )


def test_restart_after_failed_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = threading.Event()
    launches: list[str] = []
    health: list[bool] = []
    proc = Mock(spec=subprocess.Popen)
    proc.poll.return_value = None

    @contextmanager
    def admitted(
        *_args: object,
    ) -> Iterator[tuple[subprocess.Popen[bytes], Callable[[], None]]]:
        launches.append("start")
        yield proc, Mock()
        launches.append("stop")

    def mark_health(*_args: object, healthy: bool) -> None:
        health.append(healthy)

    async def probe() -> None:
        if len(launches) == 1:
            raise RuntimeError("stuck")
        stop.set()

    monkeypatch.setattr(services, "_RETRY_S", 0)
    monkeypatch.setattr(services, "hold_service", admitted)
    monkeypatch.setattr(services, "_record_health", mark_health)

    services._supervise(cast(Store, object()), "test-host", _spec(probe), stop)

    assert launches == ["start", "stop", "start", "stop"]
    assert health == [False, False, False, True]


def test_exit_is_detected_before_the_warmup_probe() -> None:
    probe = AsyncMock()
    proc = Mock(spec=subprocess.Popen)
    proc.poll.return_value = 78

    result = services._watch(proc, _spec(probe), threading.Event(), Mock(), Mock())

    assert result == "exited with status 78"
    probe.assert_not_called()


def test_slow_probe_is_cancelled() -> None:
    async def probe() -> None:
        await asyncio.Event().wait()

    spec = services.LocalService(
        "test-service", ["service"], {}, Footprint(mem_mb=100), probe, 120, 0, 0.01
    )
    proc = Mock(spec=subprocess.Popen)
    proc.poll.return_value = None

    result = services._watch(proc, spec, threading.Event(), Mock(), Mock())

    assert result == "liveness probe exceeded 0.01s"


@pytest.mark.db
def test_outage_age_survives_retries_and_clears_on_recovery(store: Store) -> None:
    from precis.workers.nursery import _detect_worker_services_down

    services._record_health(store, "maple", "embedder", healthy=False)
    assert _detect_worker_services_down(store) == []
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE app_state SET updated_at = now() - interval '11 minutes' WHERE key = %s",
            ("worker_service_down:maple:embedder",),
        )
    services._record_health(store, "maple", "embedder", healthy=False)
    assert [s.fingerprint_key for s in _detect_worker_services_down(store)] == [
        "worker-service-down:maple:embedder"
    ]
    services._record_health(store, "maple", "embedder", healthy=True)
    assert _detect_worker_services_down(store) == []
