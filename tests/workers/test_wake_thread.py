"""gr626353 — the dedicated wake thread (``start_wake_thread``).

``wake_runner`` used to run inside the serial ``run_loop`` rotation, which
only reaches it BETWEEN passes. The in-line job lane's ``embed_batch`` /
``derived_drain`` batches hold the rotation for up to ~10 min, so ``at_time``
wakes (``ci_verdict_poll`` on a release pass, quest ticks, lane parks) fired
5-19 min late. The thread runs ``run_wake_pass`` on its own ``Store`` every
``PRECIS_WAKE_INTERVAL_S``.

Real DB (``store`` fixture). ``Store.connect`` is monkeypatched to hand back a
proxy over the fixture store (``close()`` recorded, not forwarded) — the
convention of ``tests/test_scheduler_thread.py``; the shared pool is
thread-safe, which is all the thread needs of "its own" store here.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

from precis import jobrun
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.workers import state_runs, wake_runner
from precis.workers.runner import BatchResult, run_loop
from precis.workers.wake_runner import start_wake_thread

job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled
pytestmark = pytest.mark.usefixtures("job_run_enabled")


_POLL_DEADLINE_S = 10.0
_POLL_STEP_S = 0.02
#: The wake interval these tests run the thread at.
_INTERVAL_S = 0.1


class _StoreProxy:
    """Delegate to the ``store`` fixture; ``close()`` is recorded only."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def connect_proxy(store: Store, monkeypatch: pytest.MonkeyPatch) -> list[_StoreProxy]:
    proxies: list[_StoreProxy] = []

    def fake_connect(dsn: str, **kw: object) -> _StoreProxy:
        proxy = _StoreProxy(store)
        proxies.append(proxy)
        return proxy

    monkeypatch.setattr(Store, "connect", fake_connect)
    monkeypatch.setenv(wake_runner.WAKE_INTERVAL_ENV, str(_INTERVAL_S))
    return proxies


def _status_of(store: Store, ref_id: int) -> str | None:
    with store.pool.connection() as conn:
        run = jobrun.get(conn, ref_id)
        return run.state if run else None


def _park_due(store: Store) -> int:
    past = datetime.now(UTC) - timedelta(minutes=5)
    with store.tx() as conn:
        number, _ = jobrun.put(conn, "timer", "coordinator", "worker", due_at=past)
        holder = jobrun.Holder("h", "p", "b")
        held = jobrun.take(conn, number, holder, timedelta(minutes=5))
        assert held and state_runs.park(
            conn,
            number,
            held.claim,
            "waiting_time",
            wake={"kind": "at_time"},
            due_at=past,
        )
        return number


def _requeue_events(store: Store, ref_id: int) -> list[str]:
    with store.pool.connection() as conn:
        return [
            r.payload["text"]
            for r in jobrun.history(conn, [ref_id], names=["job.event"])
            if "re-queued" in r.payload["text"]
        ]


def _poll_until(predicate: Any, *, deadline_s: float = _POLL_DEADLINE_S) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(_POLL_STEP_S)
    return bool(predicate())


def test_wake_lands_within_interval_while_job_inproc_pass_blocks(
    store: Store, connect_proxy: list[_StoreProxy]
) -> None:
    """(a) The gripe's regression: a ``job_inproc`` pass holds ``run_loop``
    for 2 s; a past-due ``at_time`` row is re-queued within about one wake
    interval, long before the blocking pass returns."""
    block_s = 2.0
    block_started = threading.Event()
    block_finished = threading.Event()

    def _job_inproc_pass(batch_size: int) -> BatchResult:
        block_started.set()
        time.sleep(block_s)
        block_finished.set()
        return BatchResult(handler="job_inproc", claimed=1, ok=1, failed=0)

    job = _park_due(store)
    stop = {"flag": False}
    rotation = threading.Thread(
        target=lambda: run_loop(
            [],
            store=cast(Store, None),  # no chunk handlers: never touched
            ref_passes=[_job_inproc_pass],
            once=True,
        ),
        daemon=True,
    )
    rotation.start()
    assert block_started.wait(_POLL_DEADLINE_S), "blocking pass never started"
    t0 = time.monotonic()
    thread = start_wake_thread("fake-dsn", should_stop=lambda: stop["flag"])
    try:
        woke = _poll_until(lambda: _status_of(store, job) == "queued")
        waited = time.monotonic() - t0
        still_blocked = not block_finished.is_set()
    finally:
        stop["flag"] = True
        thread.join(timeout=_POLL_DEADLINE_S)
        rotation.join(timeout=_POLL_DEADLINE_S)
    assert woke, "past-due at_time row never re-queued"
    assert still_blocked, "wake only landed after the blocking pass returned"
    # One interval plus the pass itself and generous scheduling slack — an
    # order of magnitude under the block, three under the 5-19 min bug.
    assert waited < 1.0, f"wake took {waited:.2f}s with a {_INTERVAL_S}s interval"
    assert len(_requeue_events(store, job)) == 1
    assert not thread.is_alive()


def test_concurrent_wake_passes_requeue_a_row_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first selector holds the run through the write. A peer skips it."""
    job = _park_due(store)
    selected, release = threading.Event(), threading.Event()
    real_wake = state_runs.wake

    def delay(conn: Any, number: int) -> bool:
        assert number == job
        selected.set()
        assert release.wait(_POLL_DEADLINE_S)
        return real_wake(conn, number)

    monkeypatch.setattr(state_runs, "wake", delay)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(wake_runner.run_wake_pass, store)
        try:
            assert selected.wait(_POLL_DEADLINE_S)
            assert wake_runner.run_wake_pass(store) == {
                "claimed": 0,
                "ok": 0,
                "failed": 0,
            }
            assert _status_of(store, job) == "waiting_time"
        finally:
            release.set()
        assert first.result(timeout=_POLL_DEADLINE_S) == {
            "claimed": 1,
            "ok": 1,
            "failed": 0,
        }
    assert _status_of(store, job) == "queued"
    assert len(_requeue_events(store, job)) == 1


def test_gate_off_wakes_nothing_then_gate_on_wakes(
    store: Store, connect_proxy: list[_StoreProxy]
) -> None:
    """(c) ``gate("wake_runner")`` False -> the thread idles: no wake, no
    connection; flipping the gate on (a live ``service_config`` change) wakes
    the same row on a later tick."""
    gate_on = {"on": False}
    asked: list[str] = []

    def gate(service: str) -> bool:
        asked.append(service)
        return gate_on["on"]

    job = _park_due(store)
    stop = {"flag": False}
    thread = start_wake_thread("fake-dsn", gate=gate, should_stop=lambda: stop["flag"])
    try:
        time.sleep(10 * _INTERVAL_S)
        assert _status_of(store, job) == "waiting_time"
        assert connect_proxy == [], "gated-off thread must not open a store"
        assert set(asked) == {"wake_runner"}
        gate_on["on"] = True
        assert _poll_until(lambda: _status_of(store, job) == "queued")
    finally:
        stop["flag"] = True
        thread.join(timeout=_POLL_DEADLINE_S)
    assert not thread.is_alive()


def test_shutdown_stops_the_thread_and_closes_its_store(
    store: Store, connect_proxy: list[_StoreProxy]
) -> None:
    """(d) ``should_stop`` -> the loop exits promptly and closes its store."""
    stop = {"flag": False}
    thread = start_wake_thread("fake-dsn", should_stop=lambda: stop["flag"])
    assert _poll_until(lambda: len(connect_proxy) >= 1), "thread never connected"
    assert thread.is_alive()
    t0 = time.monotonic()
    stop["flag"] = True
    thread.join(timeout=_POLL_DEADLINE_S)
    assert not thread.is_alive()
    assert time.monotonic() - t0 < 2.0
    assert connect_proxy[0].closed


def test_pass_raise_reconnects_and_keeps_waking(
    store: Store, connect_proxy: list[_StoreProxy], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A raise out of the pass (dead connection) is logged, the store is
    dropped and reopened, and the next tick still wakes the row."""
    real = wake_runner.run_wake_pass
    calls = {"n": 0}

    def flaky(s: Any, *, limit: int = 16) -> dict[str, int]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated connection loss")
        return real(s, limit=limit)

    monkeypatch.setattr(wake_runner, "run_wake_pass", flaky)
    job = _park_due(store)
    stop = {"flag": False}
    thread = start_wake_thread("fake-dsn", should_stop=lambda: stop["flag"])
    try:
        assert _poll_until(lambda: _status_of(store, job) == "queued")
        assert len(connect_proxy) >= 2, "expected a reconnect after the raise"
    finally:
        stop["flag"] = True
        thread.join(timeout=_POLL_DEADLINE_S)
    assert connect_proxy[0].closed
    assert not thread.is_alive()
