"""Pass claims compose admission, pauses and poison failures over real runs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from unittest.mock import Mock, call

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers import claim_gates, claim_pause, pass_runs, state_runs
from precis.workers.claim_runs import Limits
from precis.workers.pass_runs import Passed, claim_for_pass
from precis_jobrun import slots
from tests.test_jobrun_claim import _policy

job_database = fixtures.job_database
job_connection = fixtures.job_connection
PAST = datetime(2000, 1, 1, tzinfo=UTC)
HOLDER = jobrun.Holder("maple", "worker", "first")
LEASE = timedelta(minutes=5)


@pytest.fixture
def connection(job_connection: psycopg.Connection[Any]) -> psycopg.Connection[Any]:
    # The job module has no application tables. Temporary helper tables keep
    # its isolated database independent of the application's migrations.
    for statement in (
        "CREATE TEMP TABLE service_config (host text, service text, prio int)",
        "CREATE TEMP TABLE host_heartbeat "
        "(host text PRIMARY KEY, ts timestamptz NOT NULL DEFAULT now(), meta jsonb)",
        "CREATE TEMP TABLE resource_slots (host text, resource text, "
        "capacity int CHECK (capacity >= 0), free int, kind text DEFAULT 'hard', "
        "PRIMARY KEY (host, resource), CHECK (free <= capacity))",
        "CREATE TEMP TABLE app_state (key text PRIMARY KEY, value text NOT NULL, "
        "updated_at timestamptz NOT NULL DEFAULT now())",
        "CREATE TEMP TABLE llm_account (name text, adapter text)",
        "CREATE TEMP TABLE model_footprint (model text PRIMARY KEY, vram_mb int)",
    ):
        job_connection.execute(statement)
    return job_connection


@pytest.fixture(autouse=True)
def pauses(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    records, parents = Mock(return_value=set()), Mock(return_value=set())
    monkeypatch.setattr(claim_pause, "paused_records", records)
    monkeypatch.setattr(claim_pause, "paused_parents", parents)
    return records, parents


@pytest.fixture(autouse=True)
def begin(monkeypatch: pytest.MonkeyPatch) -> Mock:
    started = Mock()
    monkeypatch.setattr(claim_gates.job_footprint, "begin", started)
    monkeypatch.setattr(state_runs.job_footprint, "take", lambda run: {})
    return started


def _claim(connection: psycopg.Connection[Any], **changes: Any) -> Passed:
    arguments: dict[str, Any] = dict(
        executor="lane",
        host="maple",
        target="maple",
        holder=HOLDER,
        lease=LEASE,
        code="example",
        limit=1,
        now=datetime.now(UTC),
        types={"demo"},
        limits=Limits({}, None, {}),
        policy=_policy(),
        usage={},
        ticks=0,
        pause="none",
        check_requires=False,
        reclaim=True,
        reclaim_counts=False,
        predicted_rss=lambda job_type, size_name, size_value, min_samples: None,
        actor="writer",
    )
    arguments.update(changes)
    return claim_for_pass(connection, **arguments)


def _put(connection: psycopg.Connection[Any], **values: Any) -> int:
    number, created = jobrun.put(
        connection, "demo", "lane", "writer", due_at=PAST, **values
    )
    assert created
    return number


def _get(connection: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(connection, number)
    assert run is not None
    return run


def _dead(
    connection: psycopg.Connection[Any], *, reclaims: int = 0, **values: Any
) -> int:
    reserved = values.pop("reserved", None)
    number = _put(connection, **values)
    assert jobrun.take(connection, number, HOLDER, LEASE, reserved=reserved)
    for _ in range(reclaims):
        fixtures.seed_run_fields(connection, number, lease_until=PAST)
        assert jobrun.take(connection, number, HOLDER, LEASE, reserved=reserved)
    fixtures.seed_run_fields(connection, number, lease_until=PAST)
    return number


def test_two_queued_runs_are_held_and_started_with_claim_accounting(
    connection: psycopg.Connection[Any], begin: Mock
) -> None:
    numbers = [_put(connection), _put(connection)]
    result = _claim(connection, limit=2, ticks=7, window=2)
    assert [run.id for run in result.runs] == numbers
    assert result.poisoned == []
    assert result.ticks == 9 and result.full == ("background",)
    assert begin.call_args_list == [call(number) for number in numbers]
    for run in result.runs:
        assert run == _get(connection, run.id)
        assert run.state == "running" and run.claimed_by == HOLDER
        assert run.code == "example"
        assert run.claimed_at is not None
        assert run.lease_until == run.claimed_at + LEASE
    assert connection.info.transaction_status == TransactionStatus.INTRANS


@pytest.mark.parametrize("dead", [False, True])
@pytest.mark.parametrize("pause", ["none", "record", "record_and_parent"])
def test_pause_modes_call_only_the_named_readers_and_exclude_their_runs(
    connection: psycopg.Connection[Any],
    pauses: tuple[Mock, Mock],
    begin: Mock,
    dead: bool,
    pause: Literal["none", "record", "record_and_parent"],
) -> None:
    put = _dead if dead else _put
    record, parent = put(connection), put(connection)
    records, parents = pauses
    records.return_value = {record}
    parents.return_value = {parent}
    expected = (
        [record, parent] if pause == "none" else [parent] if pause == "record" else []
    )
    result = _claim(connection, pause=pause, limit=2)
    assert [run.id for run in result.runs] == expected
    assert result.poisoned == []
    assert begin.call_args_list == [call(number) for number in expected]
    for reader, enabled in (
        (records, pause != "none"),
        (parents, pause == "record_and_parent"),
    ):
        batches = [[record, parent]] if enabled else []
        if enabled and not dead and expected:
            batches.extend([number] for number in expected)
        assert reader.call_count == len(batches)
        for observed, ids in zip(reader.call_args_list, batches, strict=True):
            supplied_connection, runs = observed.args
            assert supplied_connection is connection
            assert [run.id for run in runs] == ids
    for number in {record, parent} - set(expected):
        run = _get(connection, number)
        assert run.state == ("running" if dead else "queued")
        assert run.reclaims == 0
        if dead:
            assert run.lease_until == PAST


@pytest.mark.parametrize("cap", [1, 2])
def test_reclaim_at_cap_fails_refunds_and_records_the_ended_run(
    connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    begin: Mock,
    cap: int,
) -> None:
    old = {"host": "cedar", "slots": {"gpu": 1}}
    number = _dead(
        connection,
        reclaims=cap - 1,
        requires={"gpu": 1},
        reserved=old,
        data={"keep": True},
    )
    # Use actual slot rows for the fit and order checks. Spy on the writes
    # to retain the one-debit and two-refund assertions across both hosts.
    connection.execute(
        "INSERT INTO resource_slots (host,resource,capacity,free) VALUES "
        "('cedar','gpu',1,0),('maple','gpu',1,1)"
    )
    reserve = Mock(wraps=slots.reserve_resource_slots)
    release = Mock(wraps=slots.release_resource_slots)
    monkeypatch.setattr(
        claim_gates, "_advertised_by_host", lambda connection: {"maple": {"gpu"}}
    )
    monkeypatch.setattr(slots, "reserve_resource_slots", reserve)
    monkeypatch.setattr(slots, "release_resource_slots", release)
    result = _claim(connection, cap=cap, actor="editor")
    assert result.runs == []
    stored = _get(connection, number)
    assert result.poisoned == [stored]
    assert stored.state == "failed" and stored.reclaims == cap
    reason = (
        f"runner: reached {cap} run attempts (crash-loop guard; "
        "last reclaim: lease expiry) — failing"
    )
    assert stored.error == reason and stored.finished_at is not None
    assert stored.data == {"keep": True, "failure_class": "infra"}
    assert stored.reserved is None
    reserve.assert_called_once_with(connection, "maple", {"gpu": 1})
    assert release.call_args_list == [
        call(connection, "cedar", {"gpu": 1}),
        call(connection, "maple", {"gpu": 1}),
    ]
    assert connection.execute(
        "SELECT host,free FROM resource_slots ORDER BY host"
    ).fetchall() == [("cedar", 1), ("maple", 1)]
    events = jobrun.history(connection, [number], names=("job.poisoned",))
    assert len(events) == 1
    assert events[0].actor == "editor" and events[0].payload == {"reason": reason}
    begin.assert_not_called()


def test_reclaim_below_cap_starts_and_preserves_take_order(
    connection: psycopg.Connection[Any], begin: Mock
) -> None:
    dead, waiting = _dead(connection), _put(connection)
    result = _claim(connection, cap=2)
    assert [run.id for run in result.runs] == [dead, waiting]
    assert result.poisoned == []
    assert result.runs[0].reclaims == 1
    assert all(
        run.state == "running" and run.claimed_by == HOLDER for run in result.runs
    )
    assert begin.call_args_list == [call(dead), call(waiting)]


def test_reclaim_disabled_leaves_a_dead_lease_and_reservation_untouched(
    connection: psycopg.Connection[Any], begin: Mock
) -> None:
    number = _dead(connection, reserved={"host": "cedar", "slots": {"gpu": 1}})
    before = _get(connection, number)
    result = _claim(connection, reclaim=False, cap=1, ticks=5)
    assert result == Passed([], [], 5, ())
    assert _get(connection, number) == before
    begin.assert_not_called()


def test_empty_types_preserve_ticks_and_leave_all_work_untouched(
    connection: psycopg.Connection[Any], pauses: tuple[Mock, Mock], begin: Mock
) -> None:
    numbers = [_dead(connection), _put(connection)]
    before = [_get(connection, number) for number in numbers]
    assert _claim(connection, types=(), ticks=11) == Passed([], [], 11, ())
    assert [_get(connection, number) for number in numbers] == before
    for reader in pauses:
        reader.assert_not_called()
    begin.assert_not_called()


def test_a_refused_poison_finish_goes_to_neither_result_list(
    connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch, begin: Mock
) -> None:
    number = _dead(connection)
    finish = Mock(return_value=None)
    monkeypatch.setattr(state_runs, "finish", finish)
    result = _claim(connection, cap=1)
    assert result == Passed([], [], 0, ())
    reason = (
        "runner: reached 1 run attempts (crash-loop guard; "
        "last reclaim: lease expiry) — failing"
    )
    finish.assert_called_once_with(
        connection, number, jobrun.Claim(number, HOLDER, 2), "failed", error=reason
    )
    begin.assert_not_called()
    # A refusal does not establish a terminal failure. A later owner must
    # not inherit a failure record for a transition that did not happen.
    held = _get(connection, number)
    assert held.state == "running"
    assert "failure_class" not in (held.data or {})
    assert jobrun.history(connection, [number], names=["job.poisoned"]) == []


def test_fresh_runs_do_not_enter_the_poison_guard(
    connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    number = _put(connection)
    guard = Mock(side_effect=AssertionError("unexpected guard call"))
    monkeypatch.setattr(pass_runs, "poisoned", guard)
    assert [run.id for run in _claim(connection, cap=0).runs] == [number]
    guard.assert_not_called()


@pytest.mark.parametrize("proof", ["live", "unproven", "absent"])
def test_readoption_refunds_each_proven_reclaim_before_the_poison_guard(
    connection: psycopg.Connection[Any], begin: Mock, proof: str
) -> None:
    """Repeated restarts count only when detached compute cannot be proved live."""
    number = _put(connection, data={"keep": True})
    assert jobrun.take(connection, number, HOLDER, LEASE)
    probe = Mock(return_value="detached compute alive" if proof == "live" else None)
    for index in range(1, 4):
        fixtures.seed_run_fields(connection, number, lease_until=PAST)
        result = _claim(
            connection,
            cap=1,
            readoptable=None if proof == "absent" else probe,
        )
        stored = _get(connection, number)
        assert stored.reclaims == index
        if proof != "live":
            assert result.runs == [] and result.poisoned == [stored]
            assert stored.state == "failed"
            assert stored.data == {"keep": True, "failure_class": "infra"}
            assert jobrun.history(connection, [number], names=("job.readopted",)) == []
            begin.assert_not_called()
            break
        assert [run.id for run in result.runs] == [number]
        assert result.poisoned == [] and stored.state == "running"
        assert result.runs == [stored]
        assert stored.data == {
            "keep": True,
            "readopted": index,
            "readopted_reclaim": index,
        }
        events = jobrun.history(connection, [number], names=("job.readopted",))
        assert [event.payload for event in events] == [
            {"reclaim": reclaim, "found": "detached compute alive"}
            for reclaim in range(1, index + 1)
        ]
        assert all(event.actor == "writer" for event in events)
    assert probe.call_count == (
        3 if proof == "live" else 1 if proof == "unproven" else 0
    )


def test_fresh_runs_do_not_probe_for_readoption(
    connection: psycopg.Connection[Any],
) -> None:
    number = _put(connection)
    probe = Mock(side_effect=AssertionError("fresh work cannot be re-adopted"))
    result = _claim(connection, readoptable=probe)
    assert [run.id for run in result.runs] == [number]
    assert result.runs[0].data is None
    probe.assert_not_called()


@pytest.mark.parametrize("counts", [False, True])
def test_reclaim_counts_controls_the_fresh_claim_allowance(
    connection: psycopg.Connection[Any], counts: bool
) -> None:
    dead, waiting = _dead(connection), _put(connection)
    result = _claim(connection, reclaim_counts=counts, cap=2)
    assert [run.id for run in result.runs] == ([dead] if counts else [dead, waiting])
    assert _get(connection, waiting).state == ("queued" if counts else "running")


def test_poison_failures_keep_take_order_and_only_survivors_start(
    connection: psycopg.Connection[Any], begin: Mock
) -> None:
    dead = [_dead(connection), _dead(connection)]
    waiting = _put(connection)
    result = _claim(connection, limit=2, cap=1)
    assert [run.id for run in result.poisoned] == dead
    assert result.poisoned == [_get(connection, number) for number in dead]
    assert [run.id for run in result.runs] == [waiting]
    begin.assert_called_once_with(waiting)


def test_requires_check_is_forwarded_to_admission(
    connection: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch, begin: Mock
) -> None:
    number = _put(connection)
    capable = Mock(return_value=False)
    monkeypatch.setattr(claim_gates, "_coordinator_capability_ok", capable)
    assert _claim(connection, check_requires=True).runs == []
    assert _get(connection, number).state == "queued"
    assert capable.call_count == 1
    begin.assert_not_called()
    assert [run.id for run in _claim(connection, check_requires=False).runs] == [number]
    assert capable.call_count == 1
    begin.assert_called_once_with(number)


def test_caller_rollback_undoes_claims_poison_writes_and_finish(
    connection: psycopg.Connection[Any],
) -> None:
    dead, waiting = _dead(connection, data={"keep": True}), _put(connection)
    before = [_get(connection, number) for number in (dead, waiting)]
    history = jobrun.history(connection, [dead, waiting])
    connection.commit()
    result = _claim(connection, cap=1)
    assert [run.id for run in result.poisoned] == [dead]
    assert [run.id for run in result.runs] == [waiting]
    connection.rollback()
    assert [_get(connection, number) for number in (dead, waiting)] == before
    assert jobrun.history(connection, [dead, waiting]) == history
