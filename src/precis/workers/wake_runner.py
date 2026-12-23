"""Wake paused runs in bounded transactions. The service runs its own thread."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from mcp_dispatch_pg import Content, read
from psycopg import Connection

from precis import jobapi
from precis.utils.env import env_float
from precis.workers import sweep_runs
from precis.workers.executors import _common as common
from precis.workers.executors._common import (
    WAITING_ASK_USER as _WAITING_ASK_USER,
)
from precis.workers.executors._common import (
    WAITING_CHILDREN as _WAITING_CHILDREN,
)
from precis.workers.executors._common import (
    WAITING_MANUAL_KICK as _WAITING_MANUAL_KICK,
)
from precis.workers.executors._common import (
    WAITING_TIME as _WAITING_TIME,
)
from precis.workers.executors._common import (
    append_chunk as _append_chunk,
)
from precis.workers.executors._common import (
    set_meta as _set_meta,
)
from precis.workers.runner import BatchResult

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)


def _non_terminal_children(conn: Connection, child_job_ids: list[int]) -> list[int]:
    """Find children still running at a wake deadline."""
    if not child_job_ids:
        return []
    rows = jobapi.runs(conn, jobapi.Where(ids=child_job_ids), order="oldest")
    return [r.id for r in rows if r.state not in jobapi.TERMINAL]


def _park_why(run: jobapi.Run) -> str:
    """Render the optional wake reason as text for the audit line."""
    wake = run.wake
    payload = wake.get("payload") if isinstance(wake, dict) else None
    why = payload.get("why") if isinstance(payload, dict) else None
    if why is None:
        return ""
    text = why if isinstance(why, str) else json.dumps(why, ensure_ascii=False)
    return text.strip()[:200]


_WAKE_STATUS: dict[str, str] = {
    "children_done": _WAITING_CHILDREN,
    "at_time": _WAITING_TIME,
    "tag_cleared": _WAITING_ASK_USER,
    "tag_added": _WAITING_MANUAL_KICK,
}


def run_wake_pass(store: Store, *, limit: int = 16) -> dict[str, int]:
    """Wake and record each bounded batch in the same transaction."""
    if not jobapi.on_run():
        return {"claimed": 0, "ok": 0, "failed": 0}
    types = common.installed_job_types()
    now = datetime.now(UTC)
    ok = failed = 0

    def tag_ready(conn: Connection, run: jobapi.Run, *, added: bool) -> bool:
        payload = (run.wake or {}).get("payload") or {}
        if not isinstance(payload, dict):
            return not added
        pattern = payload.get("tag")
        if not isinstance(pattern, str):
            if not added:
                log.warning(
                    "wake_runner: job %d has waiting_ask_user but no "
                    "wake_when.payload.tag; treating as ready",
                    run.id,
                )
            return not added
        record = payload.get("record")
        if type(record) is int:
            tags = [t.value for t in read.tags_of(conn, ids=[record])]
        else:
            mark = (run.data or {}).get("open_tag")
            tags = [mark] if isinstance(mark, str) else []
        present = any(
            tag.startswith(pattern[:-1]) if pattern.endswith("*") else tag == pattern
            for tag in tags
        )
        return present if added else not present

    for label in (
        "children_done",
        "at_time",
        "tag_cleared",
        "tag_added",
        "children_deadline",
    ):
        try:
            with store.tx() as conn:
                degraded: dict[int, tuple[int | None, list[int]]] = {}
                reasons: dict[int, str] = {}

                def remember(
                    run: jobapi.Run, reasons: dict[int, str] = reasons
                ) -> None:
                    reasons[run.id] = _park_why(run)

                def overdue(
                    run: jobapi.Run,
                    degraded: dict[int, tuple[int | None, list[int]]] = degraded,
                ) -> bool:
                    children = sweep_runs.child_ids(run)
                    if not children:
                        return False
                    live = _non_terminal_children(conn, children)
                    degraded[run.id] = (run.parent, live)
                    return bool(live)

                if label == "children_done":
                    changed = sweep_runs.wake_children_done(
                        conn,
                        now=now,
                        job_types=types,
                        limit=limit,
                        before_wake=remember,
                        missing_terminal=True,
                    )
                elif label == "at_time":
                    changed = sweep_runs.wake_due(
                        conn,
                        now=now,
                        job_types=types,
                        limit=limit,
                        before_wake=remember,
                    )
                elif label == "children_deadline":
                    changed = sweep_runs.wake_children_overdue(
                        conn,
                        now=now,
                        job_types=types,
                        limit=limit,
                        check=overdue,
                        before_wake=remember,
                    )
                else:
                    added = label == "tag_added"

                    def ready(run: jobapi.Run, added: bool = added) -> bool:
                        return bool(tag_ready(conn, run, added=added))

                    changed = sweep_runs.wake_runs(
                        conn,
                        jobapi.Where(
                            job_type=types,
                            states=[_WAKE_STATUS[label]],
                            wake_kind=label,
                        ),
                        limit=limit,
                        ready=ready,
                        before_wake=remember,
                    )
                for run in changed:
                    if label == "children_deadline":
                        parent, children = degraded.get(run.id, (None, []))
                        if parent is not None:
                            Content(conn, actor=jobapi.WORKER_ACTOR).tag(
                                parent,
                                add=[f"child-failed:{child}" for child in children],
                            )
                        _set_meta(
                            conn,
                            run.id,
                            degraded_children=children,
                            wake_degraded_at=now.timestamp(),
                        )
                        note = (
                            "wake_runner: re-queued degraded (children_deadline) — still "
                            + f"non-terminal children: {children}"
                        )
                    else:
                        why = reasons.get(run.id, "")
                        note = f"wake_runner: re-queued ({label}{' — ' + why if why else ''})"
                    _append_chunk(store, run.id, "job_event", note, conn=conn)
                ok += len(changed)
        except Exception:
            failed += 1
            log.warning("wake_runner: %s raised; continuing", label, exc_info=True)
    return {"claimed": ok + failed, "ok": ok, "failed": failed}


def wake_pass_for_runner(store: Store, batch_size: int) -> BatchResult:
    """Adapter matching :data:`precis.workers.runner.RefPass` shape.

    The CLI wiring in ``cli/worker.py`` registers this closure
    directly so the round-robin loop's logging path sees the
    canonical ``(claimed, ok, failed)`` shape.
    """
    r = run_wake_pass(store, limit=batch_size)
    return BatchResult(
        handler="wake_runner",
        claimed=r["claimed"],
        ok=r["ok"],
        failed=r["failed"],
    )


# ── Dedicated wake thread (gr626353) ──────────────────────────────

#: ``service_config`` / registry name this thread gates under.
SERVICE_NAME = "wake_runner"

#: Env var overriding :data:`DEFAULT_WAKE_INTERVAL_S`.
WAKE_INTERVAL_ENV = "PRECIS_WAKE_INTERVAL_S"

#: Seconds between wake passes. A wake pass is a handful of indexed SELECTs
#: plus a status flip per ready row, so a few seconds is cheap and keeps an
#: ``at_time`` wake within one interval of its instant.
DEFAULT_WAKE_INTERVAL_S = 3.0

#: An idle thread still logs one ``payload.handler`` liveness row this often,
#: so ``conditions``' pass-dead detector (which reads those rows) sees the
#: pass alive without a row every few seconds.
_LIVENESS_LOG_EVERY_S = 60.0


def _wake_interval_s() -> float:
    return env_float(WAKE_INTERVAL_ENV, DEFAULT_WAKE_INTERVAL_S, lo=0.01)


def _sleep_with_stop_check(duration: float, should_stop: Callable[[], bool]) -> None:
    """Sleep ``duration`` s in <= 0.5 s steps, returning as soon as
    ``should_stop()`` flips so shutdown is noticed promptly."""
    remaining = duration
    while remaining > 0 and not should_stop():
        step = min(0.5, remaining)
        time.sleep(step)
        remaining -= step


def _close_quietly(store: Store | None) -> None:
    if store is not None:
        try:
            store.close()
        except Exception:
            pass


def _wake_tick(store: Store, batch_size: int, last_logged: float) -> float:
    """One wake pass plus its (rate-limited) liveness row; returns the
    monotonic time of the last logged row."""
    t0 = time.monotonic()
    r = run_wake_pass(store, limit=batch_size)
    now = time.monotonic()
    if not (r["claimed"] or r["failed"] or now - last_logged >= _LIVENESS_LOG_EVERY_S):
        return last_logged
    log.info(
        "worker: %s claimed=%d ok=%d failed=%d",
        SERVICE_NAME,
        r["claimed"],
        r["ok"],
        r["failed"],
        extra={
            "payload": {
                "handler": SERVICE_NAME,
                "claimed": r["claimed"],
                "ok": r["ok"],
                "failed": r["failed"],
                "report_only": False,
                "duration_ms": int((now - t0) * 1000),
            }
        },
    )
    return now


def _wake_thread_body(
    dsn: str,
    batch_size: int,
    gate: Callable[[str], bool] | None,
    should_stop: Callable[[], bool],
) -> None:
    """The :func:`start_wake_thread` loop body — see its docstring."""
    from precis.store import Store

    store: Store | None = None
    last_logged = float("-inf")
    while not should_stop():
        try:
            try:
                enabled = gate is None or gate(SERVICE_NAME)
            except Exception:
                # The gate is a DB-backed resolver: if it errors, skip this
                # tick rather than wake against an unknown run-control state.
                log.warning("wake thread: gate check failed; skipping", exc_info=True)
                enabled = False
            if not enabled:
                # Gate off: idle, and hand the connection back.
                _close_quietly(store)
                store = None
            else:
                if store is None:
                    try:
                        store = Store.connect(dsn)
                    except Exception:
                        log.warning(
                            "wake thread: failed to connect; retrying", exc_info=True
                        )
                if store is not None:
                    last_logged = _wake_tick(store, batch_size, last_logged)
        except Exception:
            # A bug or a dead connection must never take the worker down.
            # The store is dropped too — its connection may be the fault —
            # and reconnected on the next tick.
            log.warning("wake thread: tick failed", exc_info=True)
            _close_quietly(store)
            store = None

        _sleep_with_stop_check(_wake_interval_s(), should_stop)

    _close_quietly(store)


def start_wake_thread(
    dsn: str,
    *,
    batch_size: int = 32,
    gate: Callable[[str], bool] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> threading.Thread:
    """Start a daemon thread that runs :func:`run_wake_pass` every
    ``PRECIS_WAKE_INTERVAL_S`` (default 3 s), off the serial rotation
    (gr626353).

    ``workers/runner.py``'s ``run_loop`` runs one pass at a time, and the
    in-line job lane's ``embed_batch`` / ``derived_drain`` batches hold it
    for up to ~10 min, so the in-rotation wake pass (even interleaved) ran
    5-19 min late and an ``at_time`` ``ci_verdict_poll`` stalled a release.
    The thread has its own ``Store.connect(dsn)`` (psycopg connections are
    not usable across threads) and the rotation does not also run the pass
    (``--once`` excepted: no thread is started there).

    Safe beside other hosts' copies and the one-shot rotation pass: the
    selectors are ``FOR UPDATE SKIP LOCKED`` and each write re-checks the
    row's STATUS under a row lock (:func:`_still_in`), so a row is woken
    once however many passes race for it.

    ``gate`` is the worker's per-cycle service gate (``cli/worker.py``'s
    ``_pass_gate``), consulted each tick as ``gate("wake_runner")``: a
    ``service_config`` prio-0 row or ``--skip`` idles the thread (and closes
    its connection) within one resolver TTL, exactly as it dims the rotation
    pass. ``None`` (``--only``) means ungated.

    The thread never crashes the worker: a connect failure, gate error or
    pass exception is logged, the store is dropped, and the next tick
    reconnects. It exits when ``should_stop()`` is true.

    Returns the started daemon thread.
    """
    stop = should_stop or (lambda: False)
    thread = threading.Thread(
        target=_wake_thread_body,
        args=(dsn, batch_size, gate, stop),
        name="wake_runner",
        daemon=True,
    )
    thread.start()
    return thread


__all__ = ["run_wake_pass", "start_wake_thread", "wake_pass_for_runner"]
