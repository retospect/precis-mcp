"""Queue maintenance preserves near misses and durable halt evidence."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content
from psycopg.conninfo import make_conninfo

from precis import jobapi, jobrun, liveness
from precis.quest import loop
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.testing.content import register_type, registry_rows
from precis.utils.db import with_tcp_keepalive
from precis.workers import halt_recovery, host_liveness, scheduler, sweeper, wake_runner
from precis.workers.executors import claude_inproc
from precis.workers.job_types.plan_tick import PlanTickOutcome

job_store_connection = fixtures.job_store_connection
job_run_enabled = fixtures.job_run_enabled
pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]
HOLDER = jobrun.Holder("maple", "worker", "first")
NOW = datetime.now(UTC)


@pytest.fixture
def parent(job_store_connection: psycopg.Connection[Any]) -> int:
    # Another test of the session may have committed the toy kind.
    if "todo" not in registry_rows(job_store_connection):
        register_type(job_store_connection, type="todo", code="td")
    content = Content(job_store_connection, actor=jobapi.WORKER_ACTOR)
    record = content.put("todo", title="Maintenance parent")
    content.tag(record.id, add=["STATUS:open"])
    job_store_connection.commit()
    return record.id


def _put(conn: psycopg.Connection[Any], parent: int, **kwargs: Any) -> int:
    job_type = kwargs.pop("job_type", "maintenance-test")
    executor = kwargs.pop("executor", "coordinator")
    number, created = jobrun.put(
        conn, job_type, executor, jobapi.WORKER_ACTOR, parent=parent, **kwargs
    )
    assert created
    return number


def _dsn(conn: psycopg.Connection[Any]) -> str:
    """The connection's DSN with its password, which ``info.dsn`` leaves out."""
    return make_conninfo(conn.info.dsn, password=conn.info.password)


def _run(conn: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobapi.get(conn, number)
    assert run is not None
    return run


def _park(
    conn: psycopg.Connection[Any],
    number: int,
    state: str,
    kind: str,
    payload: dict[str, Any],
    *,
    deadline: float | None = None,
) -> None:
    assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5))
    wake: dict[str, Any] = {"kind": kind, "payload": payload}
    if deadline is not None:
        wake["deadline"] = deadline
    due = datetime.fromtimestamp(payload["ts"], UTC) if kind == "at_time" else None
    assert jobrun.wait(conn, number, HOLDER, state, wake, due)


@pytest.mark.parametrize(
    "kind",
    ["at_time", "children_done", "children_deadline", "tag_added", "tag_cleared"],
)
def test_wake_changes_only_ready_waiters(
    store: Store, job_store_connection: psycopg.Connection[Any], parent: int, kind: str
) -> None:
    conn = job_store_connection
    ready, held = _put(conn, parent), _put(conn, parent)
    if kind == "at_time":
        for number, delta in ((ready, -60), (held, 3600)):
            _park(
                conn,
                number,
                "waiting_time",
                kind,
                {
                    "ts": (NOW + timedelta(seconds=delta)).timestamp(),
                    "why": "test timer",
                },
            )
    elif kind in ("children_done", "children_deadline"):
        ended, live = _put(conn, parent), _put(conn, parent)
        assert jobrun.close(conn, ended, "succeeded")
        for number in (ready, held):
            child = ended if kind == "children_done" and number == ready else live
            deadline = (
                (NOW + timedelta(seconds=-60 if number == ready else 3600)).timestamp()
                if kind == "children_deadline"
                else None
            )
            _park(
                conn,
                number,
                "waiting_children",
                "children_done",
                {"child_job_ids": [child]},
                deadline=deadline,
            )
    else:
        other = Content(conn, actor=jobapi.WORKER_ACTOR).put(
            "todo", title="Other wake target"
        )
        Content(conn, actor=jobapi.WORKER_ACTOR).tag(
            parent, add=["manual_kick", "ask-user:approval"]
        )
        state = "waiting_manual_kick" if kind == "tag_added" else "waiting_ask_user"
        tag = "manual_kick" if kind == "tag_added" else "ask-user:*"
        records = (parent, other.id) if kind == "tag_added" else (other.id, parent)
        for number, record in zip((ready, held), records, strict=True):
            _park(conn, number, state, kind, {"record": record, "tag": tag})
    conn.commit()
    result = wake_runner.run_wake_pass(store)
    assert result["failed"] == 0
    assert _run(conn, ready).state == "queued"
    assert _run(conn, held).state.startswith("waiting_")
    assert _run(conn, ready).lease_until is None
    assert jobapi.history(conn, [ready], names=["job.event"])
    if kind == "children_deadline":
        assert (
            f"child-failed:{live}"
            in Content(conn, actor=jobapi.WORKER_ACTOR).get(parent)[0].tags
        )


@pytest.mark.parametrize("kind", ["tag_added", "tag_cleared"])
def test_wake_own_open_mark_uses_run_data(
    store: Store, job_store_connection: psycopg.Connection[Any], parent: int, kind: str
) -> None:
    conn = job_store_connection
    ready, held = _put(conn, parent), _put(conn, parent)
    for number in (ready, held):
        _park(
            conn,
            number,
            "waiting_manual_kick" if kind == "tag_added" else "waiting_ask_user",
            kind,
            {"tag": "manual:*"},
        )
    marked = ready if kind == "tag_added" else held
    assert jobrun.data_put(conn, marked, {"open_tag": "manual:kick"})
    conn.commit()
    assert wake_runner.run_wake_pass(store)["failed"] == 0
    assert _run(conn, ready).state == "queued"
    assert _run(conn, held).state.startswith("waiting_")


def test_cancelled_waiter_needs_no_override_or_lease_clear(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    number = _put(conn, parent)
    _park(
        conn,
        number,
        "waiting_time",
        "at_time",
        {"ts": (NOW - timedelta(minutes=1)).timestamp()},
    )
    assert jobrun.cancel(conn, number) == "cancelled"
    running = _put(conn, parent)
    assert jobrun.take(conn, running, HOLDER, timedelta(minutes=5))
    assert jobrun.cancel(conn, running) == "cancel_requested"
    conn.commit()
    monkeypatch.setattr(
        wake_runner.jobrow_transition,
        "wake_cancel_override",
        Mock(side_effect=AssertionError("old selector")),
    )
    monkeypatch.setattr(
        wake_runner.jobrow_lease,
        "clear_lease",
        Mock(side_effect=AssertionError("old lease write")),
    )
    assert wake_runner.run_wake_pass(store)["failed"] == 0
    assert _run(conn, number).state == "cancelled"
    assert _run(conn, running).state == "cancel_requested"


def test_due_timer_is_not_hidden_by_older_future_waiter_and_lane_sentinel(
    store: Store, job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    future, due = _put(conn, parent), _put(conn, parent)
    for number, seconds in ((future, 3600), (due, -60)):
        _park(
            conn,
            number,
            "waiting_time",
            "at_time",
            {"ts": (NOW + timedelta(seconds=seconds)).timestamp()},
        )
    conn.commit()
    assert wake_runner.run_wake_pass(store, limit=1)["ok"] == 1
    assert _run(conn, future).state == "waiting_time"
    assert _run(conn, due).state == "queued"
    early, almost = [
        _put(conn, parent, job_type=wake_runner.RUN_SLICE) for _ in range(2)
    ]
    parked_at = NOW.timestamp()
    hold = wake_runner.BREAKER_HOLD.total_seconds()
    why = (
        f"{wake_runner.LANE_PARK_WHY}run_slice: lane example pinned by params.lane "
        "is backed off until later after a host refusal"
    )
    for number, reason in ((early, why), (almost, "ordinary backoff")):
        assert jobrun.data_put(conn, number, {"lane_park_at": parked_at})
        _park(
            conn,
            number,
            "waiting_time",
            "at_time",
            {"ts": parked_at + hold, "why": reason},
        )
    conn.commit()
    assert wake_runner.run_wake_pass(store)["ok"] == 1
    assert _run(conn, early).state == "queued"
    assert _run(conn, almost).state == "waiting_time"


def test_generic_sweep_keeps_live_and_recent_claims(
    store: Store, job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    old, live, recent = [_put(conn, parent) for _ in range(3)]
    for number, lease in ((old, -7200), (live, 3600), (recent, -60)):
        assert jobrun.take(conn, number, HOLDER, timedelta(seconds=lease))
    for number in (old, live):
        fixtures.seed_run_fields(conn, number, claimed_at=NOW - timedelta(hours=3))
    conn.commit()
    candidates = sweeper._enumerate_orphans(store, 1, limit=50)
    assert [candidate.ref_id for candidate in candidates] == [old]
    assert sweeper._transition_to_failed(store, candidates[0], 1)
    assert _run(conn, old).state == "failed"
    assert _run(conn, live).state == _run(conn, recent).state == "running"


def test_silent_hosts_require_both_heartbeat_and_daemon_silence(
    store: Store, job_store_connection: psycopg.Connection[Any]
) -> None:
    from precis.utils.db_log_handler import BufferedDBLogHandler

    store.record_heartbeat("maple")
    for host, process in (("cedar", "precis-worker"), ("birch", "one-shot")):
        handler = BufferedDBLogHandler(
            _dsn(job_store_connection),
            process_name=process,
            host_name=host,
        )
        try:
            handler.emit(
                logging.LogRecord("worker", logging.INFO, "", 0, "Alive", (), None)
            )
        finally:
            handler.close()
    assert host_liveness.silent_hosts(store, []) == set()
    assert host_liveness.silent_hosts(
        store, ["maple", "cedar", "birch", "ash", "ash"]
    ) == {"birch", "ash"}


@pytest.mark.parametrize("queued", [True, False])
def test_dead_host_reaps_keep_near_misses(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
    queued: bool,
) -> None:
    conn = job_store_connection
    monkeypatch.setattr(
        sweeper, "silent_hosts", lambda _store, hosts: set(hosts) & {"maple"}
    )
    monkeypatch.setattr(sweeper, "bubble_job_failure", Mock())
    monkeypatch.setattr(sweeper, "_kill_job_container", Mock())
    dead, alive, fresh = [
        _put(conn, parent, executor="ssh_node", target_host=host)
        for host in ("maple", "cedar", "maple")
    ]
    for number in (dead, alive, fresh):
        if not queued:
            assert jobrun.take(conn, number, HOLDER, timedelta(hours=-1))
        if number != fresh:
            fixtures.seed_run_fields(conn, number, created_at=NOW - timedelta(hours=1))
        else:
            fixtures.seed_run_fields(
                conn,
                number,
                lease_until=NOW + timedelta(hours=1) if not queued else None,
            )
    conn.commit()
    count = (
        sweeper._reap_dead_node_queued(store, limit=50)
        if queued
        else sweeper._reap_dead_node_orphans(store, limit=50)
    )
    assert count == 1
    assert _run(conn, dead).state == "failed"
    assert (
        _run(conn, alive).state
        == _run(conn, fresh).state
        == ("queued" if queued else "running")
    )


def test_off_lane_close_keeps_live_lease(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    monkeypatch.setattr(sweeper, "_off_lane_since", lambda *_: NOW - timedelta(hours=6))
    dead, live = [
        _put(conn, parent, executor="ssh_node", target_host="maple") for _ in range(2)
    ]
    for number, lease in ((dead, -3600), (live, 3600)):
        assert jobrun.take(conn, number, HOLDER, timedelta(seconds=lease))
    conn.commit()
    for number, expected in ((dead, True), (live, False)):
        candidate = sweeper._PinnedJob(number, "running", "maple", "ssh_node", {})
        assert (
            sweeper._transition_off_lane_to_failed(
                store, candidate, silence_s=60, running_grace_s=300
            )
            is not None
        ) is expected
    assert _run(conn, dead).state == "failed"
    assert _run(conn, live).state == "running"


def test_queue_ttl_is_per_type_and_queued_clock(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    monkeypatch.setattr(
        sweeper, "_queue_ttl_job_types", lambda: {"short": 60, "long": 3600}
    )
    short, long, fresh = [
        _put(conn, parent, job_type=kind) for kind in ("short", "long", "short")
    ]
    for number in (short, long):
        fixtures.seed_run_fields(conn, number, queued_at=NOW - timedelta(minutes=10))
    conn.commit()
    assert sweeper._reap_overqueued(store, limit=50) == 1
    assert _run(conn, short).state == "failed"
    assert _run(conn, long).state == _run(conn, fresh).state == "queued"


def test_parking_history_reads_named_runs_and_missing_evidence(
    job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    number = _put(conn, parent, params={"engine_token": "v2"})
    assert jobrun.close(conn, number, "failed", "bad geometry")
    assert jobrun.data_put(
        conn,
        number,
        {
            "failure_class": sweeper.INVALID_GEOMETRY_CLASS,
            "retry_after": (NOW + timedelta(hours=1)).isoformat(),
        },
    )
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    content.tag(parent, add=[f"child-failed:{number}"])
    assert sweeper._transient_retry_after(conn, parent) == NOW + timedelta(hours=1)
    assert sweeper._deterministic_park_error(conn, parent) == ("bad geometry", "v2")
    missing = number + 1000000
    content.tag(parent, add=[f"child-failed:{missing}"])
    assert sweeper._transient_retry_after(conn, parent) is None
    assert sweeper._deterministic_park_error(conn, parent) == (None, None)


def test_retention_keeps_23_hour_run_with_two_hour_setting(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    old, recent = _put(conn, parent), _put(conn, parent)
    for number, hours in ((old, 25), (recent, 23)):
        assert jobrun.close(conn, number, "succeeded")
        jobrun.attach(conn, number, "transcript", "text/plain", b"audit")
        fixtures.seed_run_fields(conn, number, finished_at=NOW - timedelta(hours=hours))
    conn.commit()
    monkeypatch.setattr(sweeper, "_transcript_retention_days", lambda: 2 / 24)
    assert sweeper._gc_transcripts(store) == 1
    assert jobapi.get(conn, old) is None
    assert _run(conn, recent).state == "succeeded"


def test_doctor_supersede_forces_live_old_tick_only(
    store: Store, job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    old, current, other = [
        _put(conn, parent, job_type="doctor_tick", idem_key=key)
        for key in ("doctor:old", "doctor:current", "other:old")
    ]
    for number in (old, current, other):
        assert jobrun.take(conn, number, HOLDER, timedelta(hours=1))
        fixtures.seed_run_fields(conn, number, queued_at=NOW - timedelta(days=2))
        fixtures.seed_run_fields(conn, number, claimed_at=NOW - timedelta(days=2))
    assert scheduler._supersede_stale_doctor_ticks(store, conn, "doctor:current") == 1
    assert _run(conn, old).state == "cancelled"
    assert _run(conn, current).state == _run(conn, other).state == "running"


@pytest.mark.parametrize("dead_pin", [False, True])
def test_loop_reaps_refund_and_keep_recent_activity(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
    dead_pin: bool,
) -> None:
    conn = job_store_connection
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    other = content.put("todo", title="Protected loop")
    monkeypatch.setattr(host_liveness, "silent_hosts", lambda _store, hosts: set(hosts))
    store.sync_host_resource_slots("maple", {"gpu": 2})
    from precis.workers.executors._common import reserve_resource_slots

    numbers = []
    # The grace check compares with the wall clock, so "recent" is taken now,
    # not when the module was imported.
    now = datetime.now(UTC)
    for quest in (parent, other.id):
        number = _put(
            conn,
            quest,
            job_type="quest_tick",
            idem_key=f"quest_tick:{quest}",
            target_host="maple",
        )
        assert reserve_resource_slots(conn, "maple", {"gpu": 1})
        assert jobrun.take(
            conn,
            number,
            HOLDER,
            timedelta(hours=-1),
            reserved={"host": "maple", "slots": {"gpu": 1}},
        )
        if dead_pin:
            assert jobrun.yield_run(conn, number, HOLDER)
            fixtures.seed_run_fields(
                conn,
                number,
                created_at=now - timedelta(hours=1) if quest == parent else now,
            )
        elif quest != parent:
            jobrun.event(
                conn,
                number,
                "job.event",
                jobapi.WORKER_ACTOR,
                {"text": "still working"},
            )
        numbers.append(number)
    conn.commit()
    reap = loop._reap_dead_node_pinned_loop if dead_pin else loop._reap_orphaned_loop
    assert reap(store, parent, grace_s=300) == numbers[0]
    assert reap(store, other.id, grace_s=300) is None
    assert _run(conn, numbers[0]).state == "cancelled"
    assert _run(conn, numbers[0]).reserved is None
    assert _run(conn, numbers[1]).reserved is not None
    conn.commit()
    slots = store.resource_slots_for_host("maple")
    assert slots[0].free == 1


def _audit(text: str = "Completed") -> str:
    return "\n".join(
        json.dumps(event)
        for event in (
            {"type": "system", "subtype": "init"},
            {"type": "result", "subtype": "success", "is_error": False, "result": text},
        )
    )


def _tick(
    store: Store,
    conn: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
    *,
    halt: bool = True,
    blocked: bool = False,
) -> int:
    number = _put(conn, parent, job_type="plan_tick", executor="claude_inproc")
    assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5))
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    monkeypatch.setattr(claude_inproc, "_review_meta", lambda *_: None)
    monkeypatch.setattr(
        claude_inproc, "_build_job_result_text", lambda **_: "Tick audit"
    )
    monkeypatch.setattr(claude_inproc, "_reset_resume_streak", lambda *_: None)
    monkeypatch.setattr(claude_inproc.job_footprint, "take", lambda _: {})
    text = (
        "=== TICK CONCLUSION ===\nverdict: halt\nhalt-class: infra\nsummary: Service unavailable\n=== END ==="
        if halt
        else "Completed"
    )
    outcome = PlanTickOutcome(
        exit_code=124 if blocked else 0,
        stdout="interrupted" if blocked else _audit(text),
        stderr="",
        duration_s=1,
    )
    conn.commit()
    spec = SimpleNamespace(name="plan_tick", run=lambda **_: outcome)
    claude_inproc._run_plan_tick(store, number, spec)
    return number


def test_halt_receipt_probe_and_audit_survive_sweep(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    number = _tick(store, conn, parent, monkeypatch)
    run = _run(conn, number)
    assert run.state == "succeeded" and run.data["halt_class"] == "infra"
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    receipt = content.get(parent)[0].state["factory.halt"]
    assert isinstance(receipt, dict) and receipt["job_ref"] == number
    assert halt_recovery._receipt_safe(conn, parent, receipt)
    assert not halt_recovery._receipt_safe(
        conn, parent, {**receipt, "job_ref": number + 1}
    )
    assert halt_recovery._prior_attempt_audit(conn, parent, receipt)[0]
    fixtures.seed_run_fields(conn, number, finished_at=NOW - timedelta(days=2))
    assert jobrun.sweep(conn, NOW - timedelta(days=1), jobapi.WORKER_ACTOR) == 1
    assert halt_recovery._receipt_safe(conn, parent, receipt)
    assert halt_recovery._prior_attempt_audit(conn, parent, receipt)[0]
    assert (
        halt_recovery._probe_result(
            conn, {"probe_parent": parent, "probe_after_job": 0}, NOW
        )
        is False
    )
    assert any(change.event == "job.attempt" for change in content.history(parent))


@pytest.mark.parametrize("blocked", [False, True])
def test_probe_outcome_and_tick_admission_after_run_is_swept(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
    blocked: bool,
) -> None:
    conn = job_store_connection
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    if blocked:
        content.state(parent, "factory.halt", {"retry_released": True})
    number = _tick(store, conn, parent, monkeypatch, halt=False, blocked=blocked)
    fixtures.seed_run_fields(conn, number, finished_at=NOW - timedelta(days=2))
    assert jobrun.sweep(conn, NOW - timedelta(days=1), jobapi.WORKER_ACTOR) == 1
    state = {
        "breaker_state": "half-open",
        "probe_parent": parent,
        "probe_after_job": 0,
        "probe_started_at": NOW.isoformat(),
    }
    assert halt_recovery._probe_result(conn, state, NOW) is (not blocked)
    monkeypatch.setattr(halt_recovery, "_lock", lambda _: True)
    monkeypatch.setattr(halt_recovery, "_open_breaker", lambda _: (1, state))
    assert not halt_recovery.infra_dispatch_allowed(conn, parent)


def test_probe_availability_checks_tags_and_live_runs(
    job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    cohort = "waiting-for:outage-test"
    content.tag(parent, add=[cohort])
    assert halt_recovery._probe_available(conn, parent, cohort)
    number = _put(conn, parent)
    assert not halt_recovery._probe_available(conn, parent, cohort)
    assert jobrun.close(conn, number, "succeeded")
    content.tag(parent, add=["halt:owner"])
    assert not halt_recovery._probe_available(conn, parent, cohort)


def test_infra_trip_counts_succeeded_halts_and_global_watermark(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    other = Content(conn, actor=jobapi.WORKER_ACTOR).put("todo", title="Other victim")
    numbers = []
    for victim in (parent, parent, other.id):
        number = _put(conn, victim, job_type="plan_tick")
        assert jobrun.data_put(
            conn, number, {"halt_class": "infra", "halt": {"at": NOW.isoformat()}}
        )
        assert jobrun.close(conn, number, "succeeded")
        numbers.append(number)
    alert = Mock(return_value=(123, True))
    monkeypatch.setattr(halt_recovery, "raise_alert", alert)
    assert halt_recovery._trip(store, conn, NOW) is not None
    watermark = halt_recovery._watermark(conn)
    assert watermark == max(numbers)
    halt_recovery._save_breaker(
        conn, 123, {"breaker_state": "closed", "halt_watermark": watermark}
    )
    saved = Content(conn, actor=jobapi.WORKER_ACTOR).states("job.halt_watermark")[
        "job.halt_watermark"
    ]
    assert isinstance(saved, dict) and saved["run"] == watermark
    assert halt_recovery._trip(store, conn, NOW + timedelta(seconds=1)) is None


def test_audit_pages_to_receipt_and_holds_past_bound(
    job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    first = _put(conn, parent, job_type="plan_tick")
    jobrun.event(
        conn,
        first,
        "job.attempt",
        jobapi.WORKER_ACTOR,
        {"run": first, "retry_safe": True},
        record=parent,
    )
    receipt = {"job_ref": first}
    for _ in range(110):
        jobrun.event(conn, first, "job.event", jobapi.WORKER_ACTOR, {}, record=parent)
    assert halt_recovery._prior_attempt_audit(conn, parent, receipt)[0]
    for _ in range(900):
        jobrun.event(conn, first, "job.event", jobapi.WORKER_ACTOR, {}, record=parent)
    safe, reason = halt_recovery._prior_attempt_audit(conn, parent, receipt)
    assert not safe and "ten history pages" in reason


def test_due_receipt_releases_without_clearing_an_owner_hold(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    _tick(store, conn, parent, monkeypatch)
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    receipt = content.get(parent)[0].state["factory.halt"]
    assert isinstance(receipt, dict)
    content.state(
        parent,
        "factory.halt",
        {**receipt, "retry_at": (NOW - timedelta(minutes=1)).isoformat()},
    )
    content.tag(parent, add=["halt:owner"])
    conn.commit()
    halt_recovery.advance_halt_recovery(store)
    row = content.get(parent)[0]
    assert "waiting-for:infra" not in row.tags and "halt:owner" in row.tags
    receipt = row.state["factory.halt"]
    assert isinstance(receipt, dict) and receipt["retry_released"] is True


def test_probe_admission_uses_latest_child_and_refuses_a_second_tick(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    first = _tick(store, conn, parent, monkeypatch)
    state: dict[str, Any] = {
        "breaker_state": "open",
        "next_probe_at": (NOW - timedelta(seconds=1)).isoformat(),
    }
    monkeypatch.setattr(halt_recovery, "_open_breaker", lambda _: (123, state))
    monkeypatch.setattr(halt_recovery, "_save_breaker", Mock())
    halt_recovery.advance_halt_recovery(store)
    assert state["breaker_state"] == "half-open"
    assert state["probe_parent"] == parent and state["probe_after_job"] == first
    assert halt_recovery.infra_dispatch_allowed(conn, parent)
    _put(conn, parent, job_type="plan_tick")
    assert not halt_recovery.infra_dispatch_allowed(conn, parent)


def test_attempt_event_and_receipt_roll_back_if_the_attempt_write_fails(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    event = jobrun.event

    def fail_attempt(*args: Any, **kwargs: Any) -> int:
        if args[2] == "job.attempt":
            raise RuntimeError("attempt writer refused")
        return event(*args, **kwargs)

    monkeypatch.setattr(jobrun, "event", fail_attempt)
    with pytest.raises(RuntimeError, match="attempt writer refused"):
        _tick(store, conn, parent, monkeypatch)
    runs = jobapi.runs(conn, jobapi.Where(parent=parent, job_type="plan_tick"))
    assert len(runs) == 1 and runs[0].state == "running"
    row = Content(conn, actor=jobapi.WORKER_ACTOR).get(parent)[0]
    assert "factory.halt" not in row.state and "job.halt_probe" not in row.state


def test_recovery_parks_skip_busy_todos_and_locks_end_with_transaction(
    job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    content.state(parent, "factory.halt", {"class": "infra", "job_ref": 1})
    content.tag(parent, add=["waiting-for:infra"])
    conn.commit()
    with psycopg.connect(with_tcp_keepalive(_dsn(conn))) as peer:
        assert halt_recovery._lock_parent(peer, parent)
        assert halt_recovery._park_rows(conn) == []
        peer.commit()
        assert [row[0] for row in halt_recovery._park_rows(conn)] == [parent]
        assert not halt_recovery._lock_parent(peer, parent, skip=True)
        conn.commit()
        assert halt_recovery._lock_parent(peer, parent, skip=True)


def test_blocked_audit_holds_uncertain_park_and_safe_audit_releases_it(
    store: Store, job_store_connection: psycopg.Connection[Any], parent: int
) -> None:
    conn = job_store_connection
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    content.tag(parent, add=["ask-user:uncertain-halt-outcome", "halt:owner"])
    first = _put(conn, parent, job_type="plan_tick")
    content.state(parent, "factory.halt", {"job_ref": first})
    assert halt_recovery.release_uncertain_park(store, conn, parent) == (
        False,
        f"receipt's job {first} is gone — nothing to audit",
    )
    jobrun.event(
        conn,
        first,
        "job.attempt",
        jobapi.WORKER_ACTOR,
        {"run": first, "retry_safe": False, "audit_reason": "write attempted"},
        record=parent,
    )
    result = halt_recovery.release_uncertain_park(store, conn, parent)
    assert result is not None and not result[0] and "write attempted" in result[1]
    tags = content.get(parent)[0].tags
    assert "ask-user:uncertain-halt-outcome" in tags and "halt:owner" in tags
    second = _put(conn, parent, job_type="plan_tick")
    content.state(parent, "factory.halt", {"job_ref": second})
    jobrun.event(
        conn,
        second,
        "job.attempt",
        jobapi.WORKER_ACTOR,
        {"run": second, "retry_safe": True},
        record=parent,
    )
    result = halt_recovery.release_uncertain_park(store, conn, parent)
    assert result is not None and result[0]
    row = content.get(parent)[0]
    assert (
        "ask-user:uncertain-halt-outcome" not in row.tags and "halt:owner" in row.tags
    )
    halt = row.state["factory.halt"]
    assert isinstance(halt, dict) and halt["retry_released"] is True


def test_swept_probe_result_precedes_a_later_live_tick(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    first = _tick(store, conn, parent, monkeypatch, halt=False)
    fixtures.seed_run_fields(conn, first, finished_at=NOW - timedelta(days=2))
    assert jobrun.sweep(conn, NOW - timedelta(days=1), jobapi.WORKER_ACTOR) == 1
    _put(conn, parent, job_type="plan_tick")
    assert (
        halt_recovery._probe_result(
            conn, {"probe_parent": parent, "probe_after_job": 0}, NOW
        )
        is True
    )


def test_swept_old_tick_does_not_consume_a_new_probe_admission(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    first = _tick(store, conn, parent, monkeypatch)
    fixtures.seed_run_fields(conn, first, finished_at=NOW - timedelta(days=2))
    assert jobrun.sweep(conn, NOW - timedelta(days=1), jobapi.WORKER_ACTOR) == 1
    conn.commit()
    state: dict[str, Any] = {
        "breaker_state": "open",
        "next_probe_at": (NOW - timedelta(seconds=1)).isoformat(),
    }
    monkeypatch.setattr(halt_recovery, "_open_breaker", lambda _: (123, state))
    monkeypatch.setattr(halt_recovery, "_save_breaker", Mock())
    halt_recovery.advance_halt_recovery(store)
    assert state["breaker_state"] == "half-open" and state["probe_after_job"] == 0
    assert halt_recovery.infra_dispatch_allowed(conn, parent)
    _tick(store, conn, parent, monkeypatch, halt=False)
    assert not halt_recovery.infra_dispatch_allowed(conn, parent)


@pytest.mark.parametrize("blocked", [False, True])
def test_failed_probe_uses_persisted_meta_to_repark_or_hold(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    parent: int,
    monkeypatch: pytest.MonkeyPatch,
    blocked: bool,
) -> None:
    conn = job_store_connection
    first = _tick(store, conn, parent, monkeypatch)
    content = Content(conn, actor=jobapi.WORKER_ACTOR)
    receipt = content.get(parent)[0].state["factory.halt"]
    assert isinstance(receipt, dict)
    assert halt_recovery._release(store, conn, parent, receipt, "waiting-for:infra")
    started = datetime.now(UTC)
    second = _tick(store, conn, parent, monkeypatch, blocked=blocked)
    fixtures.seed_run_fields(conn, second, finished_at=NOW - timedelta(days=2))
    assert jobrun.sweep(conn, NOW - timedelta(days=1), jobapi.WORKER_ACTOR) == 1
    conn.commit()
    state: dict[str, Any] = {
        "breaker_state": "half-open",
        "probe_parent": parent,
        "probe_after_job": first,
        "probe_started_at": started.isoformat(),
        "cooldown_s": halt_recovery.COOLDOWN_S,
    }
    monkeypatch.setattr(halt_recovery, "_open_breaker", lambda _: (123, state))
    monkeypatch.setattr(halt_recovery, "_save_breaker", Mock())
    halt_recovery.advance_halt_recovery(store)
    assert state["breaker_state"] == "open"
    assert state["cooldown_s"] == halt_recovery.COOLDOWN_S * 2
    tags = content.get(parent)[0].tags
    if blocked:
        assert "ask-user:uncertain-halt-outcome" in tags
    else:
        assert "waiting-for:outage-123" in tags
