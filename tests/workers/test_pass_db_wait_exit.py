"""gr807861 — a pass over its bound AND blocked in a DB wait exits the process.

The 2026-11-28 subnet move froze two workers for ~17 minutes: the stuck
WARNING fired and changed nothing because the pass thread was blocked in
``psycopg``'s socket wait on a half-open connection. Now the watchdog acts
on what it detects — over the bound and inside the driver, the process
exits nonzero so the service manager restarts it. ``_abort_process`` is
monkeypatched throughout: the real ``os._exit(1)`` is the one thing that
must never run inside pytest.
"""

from __future__ import annotations

import logging
import select
import socket
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from precis.workers import activity
from precis.workers import heartbeat as hb


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Module-global state — reset between tests (mirrors
    ``test_worker_activity.py`` / ``test_pass_stuck_warning.py``)."""
    monkeypatch.setattr(activity, "_state", {})
    activity.clear()
    yield
    activity.clear()


def _blocked_in_compiled_frame(
    filename: str, func: str, entered: threading.Event, release: socket.socket
) -> None:
    """Block in a compiled frame whose filename and function name claim to
    be ``filename::func`` — the observable shape of a driver wait (or of
    pool bookkeeping), without needing a DB. Blocks in the C-level
    ``select.select`` so the compiled frame stays INNERMOST, the way a
    real socket wait is — an ``Event.wait`` would leave ``threading.py``
    frames on top, which is precisely the shape the checker must reject.
    ``release`` is the read end of a socketpair: write a byte to let the
    frame unwind."""
    code = compile(
        f"def {func}(entered, release):\n"
        "    entered.set()\n"
        "    select.select([release], [], [], 10)\n",
        filename,
        "exec",
    )
    ns: dict[str, Any] = {"select": select}
    exec(code, ns)
    ns[func](entered, release)


def _stack_check_chain(*frames: tuple[str, str]) -> bool:
    """Call ``_stack_is_db_wait`` on a compiled frame chain, INNERMOST
    frame first: ``frames[0]`` runs the check, each later ``(filename,
    func)`` frame calls the previous one. Compiling under each filename
    gives the real ``co_filename``/``co_name`` the checker keys on."""
    holder: dict[str, bool] = {}
    ns: dict[str, Any] = {
        "sys": sys,
        "threading": threading,
        "activity": activity,
        "holder": holder,
    }
    for i, (filename, func) in enumerate(frames):
        body = (
            "    holder['hit'] = activity._stack_is_db_wait(\n"
            "        sys._current_frames()[threading.get_ident()])\n"
            if i == 0
            else f"    {frames[i - 1][1]}()\n"
        )
        exec(compile(f"def {func}():\n{body}", filename, "exec"), ns)
    t = threading.Thread(target=ns[frames[-1][1]])
    t.start()
    t.join(5)
    return holder["hit"]


def test_stack_is_db_wait_recognises_driver_wait_frames() -> None:
    """``Connection.wait``/``waiting.wait_*`` — where ``conn.execute``
    bottoms out on a dead socket."""
    # The compiled wait_c leaves no frame: connection.py::wait IS innermost.
    assert _stack_check_chain(("psycopg/connection.py", "wait")) is True
    # The pure-Python waits park a selectors frame on top of the wait frame.
    assert (
        _stack_check_chain(
            ("selectors.py", "select"), ("psycopg/waiting.py", "wait_conn")
        )
        is True
    )
    assert _stack_check_chain(("psycopg/waiting.py", "wait_poll")) is True


def test_stack_is_db_wait_ignores_psycopg_bookkeeping_frames() -> None:
    """Inside the package but NOT a socket wait: pool bookkeeping
    (``psycopg_pool`` — its own ``wait`` is a threading event) and
    application callbacks reached through the driver."""
    assert _stack_check_chain(("psycopg_pool/pool.py", "wait")) is False
    assert _stack_check_chain(("psycopg/cursor.py", "execute")) is False


def test_stack_is_db_wait_ignores_callback_above_a_wait_frame() -> None:
    """A wait frame merely ANCESTRAL to running code does not qualify: a
    driver-dispatched callback (a notify handler under ``Connection.wait``)
    blocked in application logic is hung in itself, not parked on the
    socket — warn, never exit. The same tail under a selectors frame IS
    the socket wait."""
    assert (
        _stack_check_chain(
            ("myapp/handlers.py", "on_notify"),
            ("psycopg/generators.py", "execute"),
            ("psycopg/connection.py", "wait"),
        )
        is False
    )
    assert (
        _stack_check_chain(
            ("selectors.py", "select"),
            ("psycopg/waiting.py", "wait_conn"),
            ("psycopg/connection.py", "wait"),
        )
        is True
    )


def test_stack_is_db_wait_ignores_plain_frames() -> None:
    holder: dict[str, bool] = {}

    def marker() -> None:
        frame = sys._current_frames()[threading.get_ident()]
        holder["hit"] = activity._stack_is_db_wait(frame)

    marker()
    assert holder["hit"] is False


def test_warn_if_stuck_exits_nonzero_when_blocked_in_db_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(activity.STUCK_WARN_ENV, "0.05")
    exits: list[int] = []
    monkeypatch.setattr(activity, "_abort_process", exits.append)
    monkeypatch.setattr(activity, "_stack_is_db_wait", lambda frame: True)
    activity.set_pass("job_ssh_node")
    time.sleep(0.1)  # past the 0.05s threshold
    assert activity.warn_if_stuck() is True
    assert exits == [1]


def test_warn_if_stuck_warns_without_exit_in_ordinary_code(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stuck pass sleeping in its OWN code (no psycopg frame) keeps the
    warning-only behavior — no exit, no error record."""
    monkeypatch.setenv(activity.STUCK_WARN_ENV, "0.05")
    exits: list[int] = []
    monkeypatch.setattr(activity, "_abort_process", exits.append)
    entered, release = threading.Event(), threading.Event()

    def worker() -> None:
        activity.set_pass("job_ssh_node")
        entered.set()
        try:
            release.wait(10)
        finally:
            activity.clear()

    t = threading.Thread(target=worker)
    t.start()
    entered.wait(5)
    time.sleep(0.1)  # past the 0.05s threshold
    try:
        assert activity.warn_if_stuck() is True
    finally:
        release.set()
        t.join(5)
    assert exits == []
    errors = [
        r
        for r in caplog.records
        if r.name == activity.log.name and r.levelno >= logging.ERROR
    ]
    assert errors == []


def test_warn_if_stuck_exits_when_db_wait_comes_after_the_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The one-shot warning must not make the DB-wait check one-shot too:
    a pass that warns while blocked in ordinary code and only THEN freezes
    in a driver wait is still exited on a later tick."""
    monkeypatch.setenv(activity.STUCK_WARN_ENV, "0.05")
    exits: list[int] = []
    monkeypatch.setattr(activity, "_abort_process", exits.append)
    entered = threading.Event()
    go_db_wait = threading.Event()
    in_db_wait = threading.Event()
    release_r, release_w = socket.socketpair()

    def worker() -> None:
        activity.set_pass("job_ssh_node")
        entered.set()
        go_db_wait.wait(10)  # ordinary-code block: warning fires here
        _blocked_in_compiled_frame(
            "psycopg/connection.py", "wait", in_db_wait, release_r
        )

    t = threading.Thread(target=worker)
    caplog.set_level(logging.WARNING, logger=activity.log.name)
    try:
        t.start()
        assert entered.wait(5)
        time.sleep(0.1)  # past the 0.05s threshold, still in ordinary code
        assert activity.warn_if_stuck() is True
        assert exits == []
        go_db_wait.set()
        assert in_db_wait.wait(5)
        assert activity.warn_if_stuck() is True  # warned already — no 2nd WARNING
        assert exits == [1]
        assert activity.warn_if_stuck() is True  # abort is one-shot too
        assert exits == [1]
    finally:
        release_w.send(b"!")
        release_w.close()
        release_r.close()
        go_db_wait.set()
        t.join(5)
    warnings = [
        r
        for r in caplog.records
        if r.name == activity.log.name and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert all(r.levelno < logging.ERROR for r in caplog.records)


def test_warn_if_stuck_does_not_exit_on_a_stale_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stack is sampled lock-free: the overdue pass can finish and
    the SAME thread park a fresh pass in a normal DB wait before the
    watchdog decides. Exiting on the stale sample would kill the worker
    for a pass that never went over its bound — the revalidation must
    discard it."""
    monkeypatch.setenv(activity.STUCK_WARN_ENV, "0.05")
    exits: list[int] = []
    monkeypatch.setattr(activity, "_abort_process", exits.append)
    sampled = False

    def transition_on_first_sample(frame: Any) -> bool:
        nonlocal sampled
        if not sampled:
            sampled = True
            # The sampled pass finishes; the same thread starts a fresh
            # pass that parks in its own (still under-bound) DB wait.
            activity.clear()
            activity.set_pass("job_next")
        return True

    monkeypatch.setattr(activity, "_stack_is_db_wait", transition_on_first_sample)
    activity.set_pass("job_ssh_node")
    time.sleep(0.1)  # past the 0.05s threshold
    assert activity.warn_if_stuck() is False  # stale verdict discarded
    assert exits == []
    # The fresh pass is under its bound: the next tick is idle.
    assert activity.warn_if_stuck() is False
    assert exits == []


def test_warn_if_stuck_exits_under_lock_without_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exits: list[int] = []
    diagnostics: list[str] = []

    def abort(status: int) -> None:
        assert activity._lock.locked()
        exits.append(status)

    def record_diagnostic(message: str, *args: Any, **kwargs: Any) -> None:
        diagnostics.append(message)

    monkeypatch.setattr(activity.log, "warning", record_diagnostic)
    monkeypatch.setattr(activity.log, "error", record_diagnostic)
    monkeypatch.setattr(activity, "_abort_process", abort)
    monkeypatch.setattr(activity, "_stack_is_db_wait", lambda frame: True)
    activity.set_pass("job_ssh_node")

    assert activity.warn_if_stuck(threshold=0)
    assert exits == [1]
    assert diagnostics == []


def test_warn_if_stuck_does_not_exit_if_driver_wait_clears(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass stays active while its sampled driver wait returns."""
    exits: list[int] = []
    samples = iter([True, False])
    monkeypatch.setattr(activity, "_abort_process", exits.append)
    monkeypatch.setattr(activity, "_stack_is_db_wait", lambda frame: next(samples))
    activity.set_pass("job_ssh_node")

    assert activity.warn_if_stuck(threshold=0)
    assert activity.snapshot()["pass"] == "job_ssh_node"
    assert exits == []


def test_heartbeat_thread_exits_a_db_wait_blocked_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through the heartbeat loop: the pass thread is blocked
    inside a psycopg driver wait frame, the watchdog fires once and
    aborts."""
    monkeypatch.setenv(activity.STUCK_WARN_ENV, "0.05")
    monkeypatch.setattr(hb, "_THREAD_TICK_SECONDS", 0.02)
    from precis.store import Store

    monkeypatch.setattr(Store, "connect", lambda dsn, **kw: None)
    exits: list[int] = []
    monkeypatch.setattr(activity, "_abort_process", exits.append)
    entered = threading.Event()
    release_r, release_w = socket.socketpair()

    def worker() -> None:
        activity.set_pass("job_ssh_node")
        _blocked_in_compiled_frame("psycopg/connection.py", "wait", entered, release_r)

    t = threading.Thread(target=worker)
    stop = threading.Event()
    heartbeat = hb.start_heartbeat_thread("x", should_stop=stop.is_set)
    try:
        t.start()
        assert entered.wait(5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not exits:
            time.sleep(0.02)
    finally:
        release_w.send(b"!")
        release_w.close()
        release_r.close()
        stop.set()
        t.join(5)
        heartbeat.join(5)
    assert exits == [1]


def test_heartbeat_thread_only_warns_on_psycopg_bookkeeping(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The other side of the frame check: a pass blocked in a psycopg-
    named NON-wait frame (pool bookkeeping, a callback reached through
    the driver) is warned about but never exited."""
    monkeypatch.setenv(activity.STUCK_WARN_ENV, "0.05")
    monkeypatch.setattr(hb, "_THREAD_TICK_SECONDS", 0.02)
    from precis.store import Store

    monkeypatch.setattr(Store, "connect", lambda dsn, **kw: None)
    exits: list[int] = []
    monkeypatch.setattr(activity, "_abort_process", exits.append)
    entered = threading.Event()
    release_r, release_w = socket.socketpair()

    def worker() -> None:
        activity.set_pass("pool_bookkeeping")
        _blocked_in_compiled_frame("psycopg_pool/pool.py", "wait", entered, release_r)

    t = threading.Thread(target=worker)
    caplog.set_level(logging.WARNING, logger=activity.log.name)
    stop = threading.Event()
    heartbeat = hb.start_heartbeat_thread("x", should_stop=stop.is_set)
    try:
        t.start()
        assert entered.wait(5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not caplog.records:
            time.sleep(0.02)
        time.sleep(0.2)  # several more ticks: warn stays one-shot, no exit
    finally:
        release_w.send(b"!")
        release_w.close()
        release_r.close()
        stop.set()
        t.join(5)
        heartbeat.join(5)
    assert exits == []
    warnings = [r for r in caplog.records if r.name == activity.log.name]
    assert len(warnings) == 1
    assert "pool_bookkeeping" in warnings[0].getMessage()
