"""Live per-process worker activity — "what is THIS worker doing right now".

Born of the 2026-08-09 ``fetch_oa`` monopolization incident: a single
long-running pass on the serial ``claude_inproc`` lane held the worker for
hours with nothing in the logs to show it — no crash, no exception, just
silence. From the outside that is indistinguishable from a dead worker; the
only way anyone found the true cause was ``uvx py-spy dump`` against the live
process. That's an SSH-and-hope diagnostic, not something the web Status page
(or an alert) can act on.

This module is the fix: a tiny in-process registry a pass loop stamps as it
works, so "what is the worker doing" becomes a plain DB read (published via
:mod:`precis.workers.heartbeat`'s ``host_heartbeat.meta.activity``) instead
of an SSH session. It is deliberately dumb — module-level state, no DB, no
async — because it has to be callable from deep inside any pass body without
threading a context object through every signature.

Thread-safety is a plain :class:`threading.Lock` around a single dict. All
stored values are JSON-serializable (ISO-8601 UTC strings, never raw
``datetime`` objects) since the whole point is that this state gets
serialized into ``host_heartbeat.meta`` on the next beat.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback
import types
from datetime import UTC, datetime
from typing import Any

_lock = threading.Lock()

#: The single process-wide state dict. Empty before the first
#: :func:`set_pass` call — :func:`snapshot` then returns ``{}``.
_state: dict[str, Any] = {}

log = logging.getLogger(__name__)

#: gr262888 — a pass running longer than this gets one WARNING (with the
#: pass thread's stack) from the heartbeat thread. ``worker_logs`` records
#: only pass ENDS, so a 50-minute silence otherwise can't name its pass.
#: gr807861 — the warning alone changed nothing in the 2026-11-28 subnet-
#: move freeze: when the pass thread stays parked in ONE psycopg driver
#: wait for this long, the watchdog exits the process directly (see
#: :func:`warn_if_stuck`), so the service manager restarts the worker.
STUCK_WARN_SECONDS = 600.0
STUCK_WARN_ENV = "PRECIS_PASS_STUCK_WARN_SECONDS"
_STUCK_MAX_FRAMES = 40

#: Non-serialized companions to ``_state`` (guarded by ``_lock``): monotonic
#: start and thread ident of the active pass, and whether its stuck warning
#: already fired. ``_mono_start`` is None while idle.
_mono_start: float | None = None
_pass_ident: int | None = None
_stuck_warned = False

#: Pass-instance counter, bumped by every :func:`set_pass`. The watchdog
#: samples the pass thread's stack lock-free; this is the token it
#: revalidates under ``_lock`` before acting on that sample, so a pass
#: that ended (or rolled into the next one) mid-check can't be exited on
#: its stale elapsed.
_pass_seq = 0

#: Whether the gr807861 DB-wait exit was already triggered for this pass —
#: real ``os._exit`` never returns, but a monkeypatched ``_abort_process``
#: must not fire again on every later tick.
_db_wait_aborted = False

#: gr812634 — the driver wait each watched thread was last seen parked in:
#: thread ident → (wait frame, monotonic time it was first seen there).
#: Read and written only by :func:`warn_if_stuck`, i.e. the heartbeat
#: thread. A frame object is one call, so the same object on a later tick
#: means the thread never left that wait, and a different one means a
#: query returned in between. Keeping the frame referenced is what stops
#: its identity being reused for a later call.
_db_waits: dict[int, tuple[types.FrameType, float]] = {}


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def set_pass(name: str) -> None:
    """Begin a pass: state becomes ``{"pass": name, "since": <now>}``.

    Drops any previous pass's detail — a fresh pass starts with a clean
    slate, never carrying over a stale ``note()`` from whatever ran before
    it.
    """
    global _mono_start, _pass_ident, _stuck_warned, _db_wait_aborted, _pass_seq
    with _lock:
        _state.clear()
        _state["pass"] = name
        _state["since"] = _utc_now_iso()
        _mono_start = time.monotonic()
        _pass_ident = threading.get_ident()
        _stuck_warned = False
        _db_wait_aborted = False
        _pass_seq += 1


def note(detail: str) -> None:
    """Attach/update short progress text on the current pass (e.g. ``"stub
    37/120"``).

    A silent no-op when no pass is active (:func:`set_pass` was never called,
    or :func:`clear` already ran) — a pass body that calls this defensively
    on every loop iteration shouldn't have to guard for that itself. Must
    never raise: this is called from deep inside hot loops in code (like
    ``fetch_oa``) whose whole job is fetching from flaky external services,
    so a bug here must never become a NEW way for that code to fail.
    """
    try:
        with _lock:
            if "pass" not in _state:
                return
            _state["detail"] = detail
    except Exception:
        pass


def clear() -> None:
    """Pass finished: state becomes idle, remembering what just ran.

    ``last_pass`` is present only when a pass was actually active (calling
    ``clear()`` with no active pass still flips to idle, just without a
    ``last_pass`` to report).
    """
    global _mono_start, _pass_ident
    with _lock:
        _mono_start = None
        _pass_ident = None
        last_pass = _state.get("pass")
        _state.clear()
        _state["idle"] = True
        if last_pass is not None:
            _state["last_pass"] = last_pass
        _state["finished"] = _utc_now_iso()


def snapshot() -> dict[str, Any]:
    """Thread-safe shallow copy of the current state for a heartbeat thread
    to publish. ``{}`` before :func:`set_pass` has ever been called."""
    with _lock:
        return dict(_state)


#: A chunk handler batch tracked for the stuck warning ONLY. Deliberately
#: not in ``_state``: handlers must not appear in the published
#: ``meta.activity`` (the pass-wedged probe would see them). Guarded by
#: ``_lock``.
_tracked: dict[str, Any] | None = None


def track(name: str) -> None:
    """Start stuck-warning tracking for ``name`` without touching
    :func:`snapshot`."""
    global _tracked, _db_wait_aborted
    with _lock:
        _tracked = {
            "name": name,
            "start": time.monotonic(),
            "ident": threading.get_ident(),
            "warned": False,
        }
        _db_wait_aborted = False


def untrack() -> None:
    """End :func:`track`."""
    global _tracked
    with _lock:
        _tracked = None


def _stuck_threshold() -> float:
    raw = os.environ.get(STUCK_WARN_ENV)
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return STUCK_WARN_SECONDS


def _is_psycopg_wait_frame(frame: types.FrameType) -> bool:
    """One frame blocked in a driver socket wait: a ``wait``/``wait_*``
    function inside the ``psycopg`` package itself (``Connection.wait``,
    ``waiting.wait``/``wait_conn``/``wait_select``/…). Being inside the
    package is not enough — psycopg pool bookkeeping lives under
    ``psycopg_pool`` (its own ``wait`` is a threading event, not a socket),
    and driver frames like ``Cursor.execute`` merely call INTO the wait.
    """
    filename = frame.f_code.co_filename.replace("\\", "/")
    name = frame.f_code.co_name
    return "/psycopg/" in f"/{filename}" and (
        name == "wait" or name.startswith("wait_")
    )


def _is_selector_frame(frame: types.FrameType) -> bool:
    """Stdlib selector frame a pure-Python driver wait parks in —
    ``selectors.*::select`` around the C-level ``poll``/``epoll`` call
    (which itself leaves no Python frame). The only non-driver frame
    allowed ABOVE the wait frame; anything else there is running code,
    not a parked socket.
    """
    filename = frame.f_code.co_filename.replace("\\", "/")
    return f"/{filename}".endswith("/selectors.py")


def _db_wait_frame(frame: types.FrameType | None) -> types.FrameType | None:
    """The psycopg driver wait frame the thread is PARKED in — i.e. it is
    blocked in a libpq read on the connection — else None. ``conn.execute``
    and friends bottom out in ``Connection.wait`` → ``waiting.wait_*``;
    the compiled ``wait_c`` leaves no frame so ``connection.py::wait`` is
    innermost there, while the pure-Python waits add a
    ``selectors.py`` select on top. That is the failure mode keepalives
    exist for (gr807861): the peer is gone, the kernel default would not
    notice for ~2 h, and no server-side timeout fires because nothing is
    being sent.

    The wait must be innermost, modulo those selector frames: frames are
    walked from the inside out and the first non-selector frame must BE
    the driver wait frame. A wait frame merely ANCESTRAL to running code
    — e.g. a notify handler or wait callback the driver dispatched, now
    blocked in application logic — means the pass is hung in itself, not
    on a dead socket, and does not qualify.

    The returned frame lives as long as that one driver round trip: the
    wait loops on its selector until the statement's result is in, so the
    frame identifies the wait (see :data:`_db_waits`).
    """
    while frame is not None:
        if _is_psycopg_wait_frame(frame):
            return frame
        if not _is_selector_frame(frame):
            return None
        frame = frame.f_back
    return None


def _held_db_wait(
    ident: int, frame: types.FrameType | None, now: float
) -> tuple[types.FrameType | None, float]:
    """Record the driver wait thread ``ident`` is parked in and return it
    with the seconds it has been seen there: ``(None, 0.0)`` outside a
    wait, ``(frame, 0.0)`` for a wait first seen on this tick."""
    wait = _db_wait_frame(frame)
    if wait is None:
        _db_waits.pop(ident, None)
        return None, 0.0
    seen = _db_waits.get(ident)
    if seen is not None and seen[0] is wait:
        return wait, now - seen[1]
    _db_waits[ident] = (wait, now)
    return wait, 0.0


def _abort_process(status: int) -> None:
    """``os._exit`` under a module-level name so tests can monkeypatch it.

    A graceful shutdown is impossible here by definition — the pass
    thread is wedged in a socket read, so even atexit pool-close would
    block on it (see :func:`precis.store.pool.create_pool`'s close-at-exit
    note). The kernel reaping the process's sockets IS the cleanup, and
    the nonzero status is what tells the service manager to restart.
    """
    os._exit(status)


def warn_if_stuck(threshold: float | None = None) -> bool:
    """Called from the heartbeat thread on every tick: if the active pass
    has run longer than the threshold, log ONE WARNING naming it, its
    elapsed time and the pass thread's current stack. Returns True while
    an over-bound pass is seen. Never raises.

    gr807861 — acting on what this already detects: when the pass thread
    is frozen inside the psycopg driver's socket wait, the process exits
    nonzero once so the service manager restarts the worker — the backstop
    for a pass hung on a connection no retry in this process could free.
    A stuck pass in ordinary code still only gets the warning.

    gr812634 — frozen means the thread stayed parked in the SAME driver
    wait for the whole bound, not that a long pass was inside a query when
    it was sampled: ``paper_reconcile`` works through short queries for
    more than ten minutes, and exiting on one sample restarted two workers
    every 14 minutes for a day. So every tick, over the bound or not,
    records the wait the watched thread is parked in (:data:`_db_waits`);
    a query that returns leaves a different frame behind and the clock
    starts again. The check runs on every tick because a pass can freeze
    long after its one-shot warning fired."""
    global _stuck_warned, _db_wait_aborted
    try:
        limit = _stuck_threshold() if threshold is None else threshold
        over = False
        warned = False
        elapsed = 0.0
        name = ""
        ident: int | None = None
        seq: int | None = None
        tracked: dict[str, Any] | None = None
        watched: set[int] = set()
        with _lock:
            now = time.monotonic()
            if _mono_start is not None and _pass_ident is not None:
                watched.add(_pass_ident)
            if _tracked is not None:
                watched.add(_tracked["ident"])
            if (
                _mono_start is not None
                and "pass" in _state
                and now - _mono_start >= limit
            ):
                over = True
                warned = _stuck_warned
                elapsed = now - _mono_start
                name = _state["pass"]
                ident = _pass_ident
                seq = _pass_seq
            elif _tracked is not None and now - _tracked["start"] >= limit:
                over = True
                warned = _tracked["warned"]
                elapsed = now - _tracked["start"]
                name = _tracked["name"]
                ident = _tracked["ident"]
                tracked = _tracked
        frames = sys._current_frames() if watched else {}
        waits = {i: _held_db_wait(i, frames.get(i), now) for i in watched}
        for gone in [i for i in _db_waits if i not in watched]:
            del _db_waits[gone]
        if not over:
            return False
        frame = frames.get(ident) if ident is not None else None
        wait, held = waits.get(ident, (None, 0.0)) if ident is not None else (None, 0.0)
        if ident is not None and wait is not None and held >= limit:
            # Pass transitions take this lock, but the driver can return
            # independently, so resample immediately before exiting. No
            # logging on this path: both warning and error handlers can
            # synchronously flush to Postgres.
            with _lock:
                still = (
                    _mono_start is not None and _pass_seq == seq
                    if seq is not None
                    else tracked is not None and _tracked is tracked
                )
                if not still:
                    return False
                if _db_wait_aborted:
                    return True
                if _db_wait_frame(sys._current_frames().get(ident)) is wait:
                    _db_wait_aborted = True
                    _abort_process(1)
                    return True
            wait = None  # it returned between the sample and the check
        if wait is not None and held > 0:
            # Parked in one wait since an earlier tick: possibly the dead
            # peer the exit above is for, and logging could park this
            # thread on the same database. The warning waits for a tick
            # that sees the thread out of that wait.
            return True
        if not warned:
            with _lock:
                if seq is not None:
                    if _mono_start is None or _pass_seq != seq or _stuck_warned:
                        return True
                    _stuck_warned = True
                else:
                    if tracked is None or _tracked is not tracked or tracked["warned"]:
                        return True
                    tracked["warned"] = True
            stack = traceback.format_stack(frame) if frame is not None else []
            stack_txt = "".join(stack[-_STUCK_MAX_FRAMES:]).rstrip()
            log.warning(
                "worker: pass %s running for %.0fs (> %.0fs); pass thread stack:\n%s",
                name,
                elapsed,
                limit,
                stack_txt or "<unavailable>",
                extra={
                    "payload": {
                        "handler": name,
                        "stuck": True,
                        "elapsed_s": round(elapsed, 1),
                    }
                },
            )
        return True
    except Exception:
        return False


__all__ = ["clear", "note", "set_pass", "snapshot", "track", "untrack", "warn_if_stuck"]
