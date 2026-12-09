"""Run admission gates use real slot, heartbeat and service statements."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from psycopg.types.json import Jsonb

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.workers import claim_gates as gates
from precis.workers import footprint_admission, slice_host_health
from precis.workers.claim_gates import Gates
from precis.workers.claim_runs import Admission, Limits, claim_runs
from precis.workers.executors import _common
from tests.test_claim_order import _run
from tests.test_jobrun_claim import _policy

job_database = fixtures.job_database
job_connection = fixtures.job_connection
NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)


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


def _gates(connection: Any, **changes: Any) -> Gates:
    arguments: dict[str, Any] = dict(
        executor="lane",
        host="maple",
        check_requires=False,
        build_holds=dict,
        predicted_rss=lambda job_type, size_name, size_value, min_samples: None,
        now=NOW,
    )
    arguments.update(changes)
    return Gates(connection, **arguments)


def _advertise(
    connection: Any,
    resources: dict[str, int],
    *,
    host: str = "maple",
    meta: dict[str, Any] | None = None,
) -> None:
    connection.execute(
        "INSERT INTO host_heartbeat (host, meta) VALUES (%s, %s) "
        "ON CONFLICT (host) DO UPDATE SET ts = now(), meta = EXCLUDED.meta",
        (host, Jsonb(meta or {})),
    )
    for resource, capacity in resources.items():
        connection.execute(
            "INSERT INTO resource_slots (host, resource, capacity, free) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (host, resource) "
            "DO UPDATE SET capacity = EXCLUDED.capacity, free = EXCLUDED.free",
            (host, resource, capacity, capacity),
        )


def _free(connection: Any, resource: str, host: str = "maple") -> int:
    row = connection.execute(
        "SELECT free FROM resource_slots WHERE host = %s AND resource = %s",
        (host, resource),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _slice(connection: Any, **changes: Any) -> jobrun.Run:
    _advertise(connection, {"builder": 1, "repo_checkout": 1, "git": 1})
    return _run(job_type="run_slice", **changes)


def test_a_fresh_slice_waits_while_its_host_is_unhealthy(
    connection: Any,
) -> None:
    run = _slice(connection)
    connection.execute(
        "INSERT INTO app_state (key, value) VALUES (%s, %s)",
        (
            slice_host_health.PREFIX + "maple",
            json.dumps({"until": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}),
        ),
    )
    policy = _gates(connection)
    assert policy.admit(run, False) is None
    assert policy.admit(run, True) == Admission()
    connection.execute("DELETE FROM app_state")
    assert policy.admit(run, False) == Admission()


def test_a_service_pin_excludes_hosts_outside_its_enabled_set(connection: Any) -> None:
    run = _run(job_type="graph_garden")
    connection.execute("INSERT INTO service_config VALUES ('cedar', 'graph_garden', 1)")
    assert _gates(connection).admit(run, False) is None
    connection.execute("DELETE FROM service_config")
    assert _gates(connection).admit(run, False) == Admission()


def test_a_declared_capability_must_be_advertised_when_checking_requires(
    connection: Any,
) -> None:
    run = _run(job_type="quest_tick", target_host="cedar")
    assert _gates(connection, check_requires=True).admit(run, False) is None
    assert _gates(connection, check_requires=False).admit(run, False) == Admission()
    _advertise(connection, {"claude_bin": 1}, host="maple")
    assert _gates(connection, check_requires=True).admit(run, False) is None
    _advertise(connection, {"claude_bin": 1}, host="cedar")
    assert _gates(connection, check_requires=True).admit(run, False) == Admission()


def test_placement_waits_for_the_host_to_advertise_all_tokens(connection: Any) -> None:
    run = _slice(connection)
    connection.execute("DELETE FROM resource_slots WHERE resource = 'git'")
    assert _gates(connection).admit(run, False) is None
    _advertise(connection, {"git": 1})
    assert _gates(connection).admit(run, False) == Admission()


def test_a_second_fresh_slice_waits_for_another_pass(connection: Any) -> None:
    run = _slice(connection)
    policy = _gates(connection)
    assert policy.admit(run, False) == Admission()
    assert policy.admit(run, False) is None
    assert policy.admit(run, True) == Admission()
    assert _gates(connection).admit(run, False) == Admission()


def test_a_fresh_slice_waits_for_the_build_overlap_lock(
    connection: Any, job_database: fixtures._Database
) -> None:
    run = _slice(connection)
    holds = Mock(return_value={})
    policy = _gates(connection, build_holds=holds)
    with job_database.connect() as other:
        assert other.execute(
            "SELECT pg_try_advisory_xact_lock(hashtext(%s)::bigint)",
            ("factory:build-overlap",),
        ).fetchone() == (True,)
        assert policy.admit(run, False) is None
        holds.assert_not_called()
        assert policy.admit(run, True) == Admission()
    assert policy.admit(run, False) == Admission()
    holds.assert_called_once_with()


def test_a_fresh_slice_waits_while_its_parent_is_held(connection: Any) -> None:
    run = _slice(connection, parent=17)
    assert _gates(connection, build_holds=lambda: {17: None}).admit(run, False) is None
    assert (
        _gates(connection, build_holds=lambda: {17: None}).admit(run, True)
        == Admission()
    )
    assert _gates(connection, build_holds=dict).admit(run, False) == Admission()


def test_a_held_fresh_slice_logs_one_line_per_interval(
    connection: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(gates, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    recent = dict.fromkeys(range(-1024, 0), 1000.0)
    recent[-999] = 100.0  # stale: logged more than the interval ago
    monkeypatch.setattr(gates, "_HOLD_LOGGED", recent)
    run = _slice(connection, parent=17)
    with caplog.at_level(logging.INFO, logger=gates.log.name):
        assert (
            _gates(connection, build_holds=lambda: {17: None}).admit(run, False) is None
        )
        for _ in range(2):
            gate = _gates(connection, build_holds=lambda: {17: 99})
            assert gate.admit(run, False) is None
    # A full pass neither evicts fresh entries to admit a new one nor keeps
    # the stale one; the refused candidate got exactly one line.
    assert -1024 in gates._HOLD_LOGGED
    assert -999 not in gates._HOLD_LOGGED
    assert len(gates._HOLD_LOGGED) == 1024
    clock[0] += gates._HOLD_LOG_INTERVAL_S + 1
    with caplog.at_level(logging.INFO, logger=gates.log.name):
        assert (
            _gates(connection, build_holds=lambda: {17: 99}).admit(run, False) is None
        )
    lines = [
        r.getMessage() for r in caplog.records if "build overlap" in r.getMessage()
    ]
    assert (
        lines
        == [f"claim: job {run.id} held by build overlap: parent 17, holder 99"] * 2
    )


def test_a_fresh_slice_waits_until_its_launch_footprint_fits(
    connection: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.workers.job_types.run_slice import work_footprint

    run = _slice(connection)
    monkeypatch.setattr(_common, "_launch_refusal_logged", {})
    requirements = work_footprint(connection, "slice").requirements()
    _advertise(connection, requirements)
    resource = next(iter(requirements))
    connection.execute(
        "UPDATE resource_slots SET free = 0 WHERE resource = %s", (resource,)
    )
    with caplog.at_level(logging.INFO):
        assert _gates(connection).admit(run, False) is None
    assert "launch does not fit the spawn ledger" in caplog.text
    assert _gates(connection).admit(run, True) == Admission()
    _advertise(connection, requirements)
    assert _gates(connection).admit(run, False) == Admission()
    for resource, units in requirements.items():
        assert _free(connection, resource) == units


@pytest.mark.parametrize("footprint_only", [False, True])
def test_memory_pressure_on_the_reservation_host_defers_heavy_runs(
    connection: Any, footprint_only: bool
) -> None:
    _advertise(connection, {"gpu": 1, "mem_mb": 100}, host="cedar")
    connection.execute(
        "INSERT INTO resource_slots (host, resource, capacity, free, kind) "
        "VALUES ('cedar', 'mem', 1, 0, 'soft')"
    )
    run = _run(
        target_host="cedar",
        requires={} if footprint_only else {"gpu": 1},
        data={"footprint_req": 10} if footprint_only else {},
    )
    assert _gates(connection).admit(run, False) is None
    assert _gates(connection).admit(_run(target_host="cedar"), False) == Admission()
    assert _free(connection, "gpu", "cedar") == 1
    connection.execute("UPDATE resource_slots SET free = 1 WHERE resource = 'mem'")
    admission = _gates(connection).admit(run, False)
    assert admission is not None
    assert admission.reserved == {
        "host": "cedar",
        "slots": {"mem_mb": 10} if footprint_only else {"gpu": 1},
    }


def test_an_unserved_model_waits_through_the_affinity_grace(connection: Any) -> None:
    run = _run(requires={"llm:example": 1})
    policy = _gates(connection)
    assert policy.admit(run, False) is None
    boundary = replace(
        run, created_at=NOW - timedelta(minutes=gates.LLM_AFFINITY_GRACE_MIN)
    )
    assert policy.admit(boundary, False) is None
    later = replace(boundary, created_at=boundary.created_at - timedelta(seconds=1))
    assert policy.admit(later, False) == Admission()
    _advertise(connection, {"llm:example": 1})
    admission = _gates(connection).admit(run, False)
    assert admission is not None
    assert admission.reserved == {"host": "maple", "slots": {"llm:example": 1}}


def test_a_missing_requirement_waits_while_the_reservation_host_is_recently_dark(
    connection: Any,
) -> None:
    run = _run(target_host="cedar", requires={"gpu": 1})
    _advertise(connection, {"gpu": 1}, host="cedar")
    connection.execute("UPDATE host_heartbeat SET ts = now() - interval '20 minutes'")
    assert _gates(connection).admit(run, False) is None
    _advertise(connection, {"gpu": 1}, host="cedar")
    admission = _gates(connection).admit(run, False)
    assert admission is not None
    assert admission.reserved == {"host": "cedar", "slots": {"gpu": 1}}


def test_insufficient_resource_slots_refuse_without_a_partial_reservation(
    connection: Any,
) -> None:
    _advertise(connection, {"alpha": 2, "omega": 1})
    connection.execute("UPDATE resource_slots SET free = 0 WHERE resource = 'omega'")
    run = _run(requires={"alpha": 2, "omega": 1})
    policy = _gates(connection)
    assert policy.admit(run, False) is None
    assert _free(connection, "alpha") == 2
    connection.execute("UPDATE resource_slots SET free = 1 WHERE resource = 'omega'")
    admission = policy.admit(run, False)
    assert admission is not None
    assert admission.reserved == {"host": "maple", "slots": run.requires}
    assert _free(connection, "alpha") == _free(connection, "omega") == 0


def test_a_footprint_veto_refunds_the_slots_until_a_card_can_fit(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_VRAM_MARGIN_MB", "0")
    _advertise(connection, {"gpu": 1, "vram_mb": 100, "vram_card_mb": 5})
    connection.execute("INSERT INTO model_footprint VALUES ('example-model', 10)")
    run = _run(requires={"gpu": 1}, params={"model": "example-model"})
    assert _gates(connection).admit(run, False) is None
    assert _free(connection, "gpu") == 1
    assert _free(connection, "vram_mb") == 100
    _advertise(connection, {"vram_card_mb": 100})
    admission = _gates(connection).admit(run, False)
    assert admission is not None
    assert admission.reserved == {"host": "maple", "slots": {"gpu": 1, "vram_mb": 10}}
    assert _free(connection, "gpu") == 0
    assert _free(connection, "vram_mb") == 90


def test_admission_carries_the_reservation_but_does_not_write_the_run(
    connection: Any,
) -> None:
    _advertise(connection, {"gpu": 2})
    run = _run(requires={"gpu": 1})
    assert _gates(connection).admit(run, False) == Admission(
        reserved={"host": "maple", "slots": {"gpu": 1}},
        data={"requires_dropped": None},
    )
    assert _free(connection, "gpu") == 1
    assert run.reserved is None and run.data is None
    assert _gates(connection).admit(_run(), False) == Admission()


def test_dropped_requirements_are_sorted_and_a_reserving_claim_removes_the_stamp(
    connection: Any,
) -> None:
    run = _run(requires={"omega": 1, "alpha": 1})
    admission = _gates(connection).admit(run, False)
    assert admission == Admission(data={"requires_dropped": ["alpha", "omega"]})
    run = replace(run, data=admission.data)
    _advertise(connection, {"omega": 1, "alpha": 1})
    admission = _gates(connection).admit(run, False)
    assert admission == Admission(
        reserved={"host": "maple", "slots": run.requires},
        data={"requires_dropped": None},
    )


def test_refund_returns_exactly_the_supplied_slots_on_the_named_host(
    connection: Any,
) -> None:
    _advertise(connection, {"gpu": 5, "other": 5}, host="cedar")
    connection.execute("UPDATE resource_slots SET free = 0")
    policy = _gates(connection)
    run = _run(target_host="maple", reserved={"host": "maple", "slots": {"gpu": 5}})
    policy.refund(run, {"host": "cedar", "slots": {"gpu": 2}})
    assert _free(connection, "gpu", "cedar") == 2
    assert _free(connection, "other", "cedar") == 0
    for reservation in (None, {}, {"host": "cedar"}, {"slots": {"gpu": 3}}):
        policy.refund(run, reservation)
    assert _free(connection, "gpu", "cedar") == 2


@pytest.mark.parametrize("end", ["commit", "rollback"])
def test_serialization_refuses_a_held_name_until_the_other_transaction_ends(
    connection: Any, job_database: fixtures._Database, end: str
) -> None:
    policy = _gates(connection)
    with job_database.connect() as other:
        assert other.execute(
            "SELECT pg_try_advisory_xact_lock(hashtext(%s)::bigint)", ("claim:test",)
        ).fetchone() == (True,)
        assert not policy.serialize("claim:test")
        assert policy.serialize("claim:other")
        getattr(other, end)()
        assert policy.serialize("claim:test")


def test_build_holds_are_lazy_and_cached_once_for_two_fresh_slices(
    connection: Any,
) -> None:
    run = _slice(connection, parent=17)
    holds = Mock(return_value={17: None})
    policy = _gates(connection, build_holds=holds)
    assert policy.admit(_run(), False) == Admission()
    assert policy.admit(run, True) == Admission()
    holds.assert_not_called()
    assert policy.admit(run, False) is None
    assert policy.admit(replace(run, id=2), False) is None
    holds.assert_called_once_with()


def test_claimed_opens_segments_and_notes_model_use_only_after_a_successful_take(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    begin = Mock()
    monkeypatch.setattr(gates.job_footprint, "begin", begin)
    policy = _gates(connection)
    run = _run(target_host="cedar", params={"model": "example-model"})
    assert policy.admit(run, False) == Admission()
    begin.assert_not_called()
    assert connection.execute("SELECT key FROM app_state").fetchall() == []
    policy.claimed([run])
    begin.assert_called_once_with(run.id)
    assert footprint_admission.last_models(connection, ["cedar"]) == {
        "cedar": "example-model"
    }


def test_claim_runs_retains_the_reservation_and_applies_the_data_patch(
    connection: Any,
) -> None:
    _advertise(connection, {"gpu": 1})
    number, created = jobrun.put(
        connection,
        "demo",
        "lane",
        "writer",
        requires={"gpu": 1},
        due_at=NOW - timedelta(days=1),
        data={"requires_dropped": ["gpu"], "keep": True},
    )
    assert created
    policy = _gates(connection)
    result = claim_runs(
        connection,
        executor="lane",
        host="maple",
        target="maple",
        holder=jobrun.Holder("maple", "worker", "first"),
        lease=timedelta(minutes=5),
        code="example",
        limit=1,
        now=NOW,
        policy=_policy(),
        usage={},
        ticks=0,
        limits=Limits({"demo": 1}, 2, {}),
        types={"demo"},
        paused=lambda runs: (),
        admit=policy.admit,
        refund=policy.refund,
        serialize=policy.serialize,
    )
    assert [run.id for run in result.runs] == [number]
    stored = jobrun.get(connection, number)
    assert stored is not None
    assert stored.reserved == {"host": "maple", "slots": {"gpu": 1}}
    assert stored.data == {"keep": True}
    assert _free(connection, "gpu") == 0


def test_science_rss_comes_from_the_caller_and_is_cached_for_the_pass(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(footprint_admission.RSS_MARGIN_ENV, "1")
    forbidden = Mock(side_effect=AssertionError("legacy job read"))
    monkeypatch.setattr(footprint_admission, "predicted_rss_mb", forbidden)
    _advertise(connection, {"mem_mb": 100})
    read = Mock(return_value=20.0)
    policy = _gates(connection, executor="ssh_node", predicted_rss=read)
    run = _run(data={"size": {"name": "atoms", "value": 10}})
    expected = Admission(
        reserved={"host": "maple", "slots": {"mem_mb": 20}},
        data={"requires_dropped": None},
    )
    assert policy.admit(run, False) == expected
    assert policy.admit(replace(run, id=2), True) == expected
    read.assert_called_once_with(
        "demo", "atoms", "10", footprint_admission.min_samples()
    )
    forbidden.assert_not_called()
    assert _free(connection, "mem_mb") == 60


def test_science_rss_is_not_read_without_memory_advertisement_or_for_slices(
    connection: Any,
) -> None:
    read = Mock(side_effect=AssertionError("unexpected RSS lookup"))
    policy = _gates(connection, executor="ssh_node", predicted_rss=read)
    assert policy.admit(_run(), False) == Admission()
    run = _slice(connection)
    _advertise(connection, {"mem_mb": 100})
    policy = _gates(connection, executor="ssh_node", predicted_rss=read)
    assert policy.admit(run, True) == Admission()
    read.assert_not_called()


def test_the_admitted_gpu_card_is_carried_by_the_reservation(
    connection: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _advertise(connection, {"gpu": 1, "vram_mb": 100})
    monkeypatch.setattr(
        footprint_admission, "admission_units", lambda *args, **kwargs: {"vram_mb": 10}
    )
    monkeypatch.setattr(
        footprint_admission, "admission_block", lambda *args, **kwargs: (None, 2)
    )
    admission = _gates(connection).admit(_run(requires={"gpu": 1}), False)
    assert admission == Admission(
        reserved={"host": "maple", "slots": {"gpu": 1, "vram_mb": 10}, "gpu_card": 2},
        data={"requires_dropped": None},
    )


def test_a_lane_map_is_lazy_cached_and_skipped_for_an_adapter_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gates, "_service_pinned_hosts", lambda conn: {})
    monkeypatch.setattr(gates, "_advertised_by_host", lambda conn: {})
    monkeypatch.setattr(gates, "_mem_pressured_hosts", lambda conn: set())
    read = Mock(return_value={"code": "codex_exec"})
    monkeypatch.setattr(gates, "lane_adapter_map", read)
    connection = object()
    policy = _gates(connection)
    read.assert_not_called()
    assert policy._lane_adapters_for(gates._meta(_run())) is None
    run = _run(job_type="run_slice", params={"lane": "code"})
    stamped = replace(run, data={"adapter": "claude_p"})
    assert policy._lane_adapters_for(gates._meta(stamped)) is None
    assert policy._lane_adapters_for(gates._meta(run)) == {"code": "codex_exec"}
    assert policy._lane_adapters_for(gates._meta(run)) == {"code": "codex_exec"}
    read.assert_called_once_with(connection)


def test_an_unreadable_lane_map_keeps_the_builder_floor_for_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gates, "_service_pinned_hosts", lambda conn: {})
    monkeypatch.setattr(gates, "_advertised_by_host", lambda conn: {})
    monkeypatch.setattr(gates, "_mem_pressured_hosts", lambda conn: set())
    read = Mock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(gates, "lane_adapter_map", read)
    policy = _gates(object())
    run = _run(job_type="run_slice", params={"lane": "code"})
    assert policy._lane_adapters_for(gates._meta(run)) == {}
    assert policy._lane_adapters_for(gates._meta(run)) == {}
    read.assert_called_once()


def test_the_helper_projection_uses_run_fields_and_only_supported_scratch_keys() -> (
    None
):
    run = _run(
        job_type="demo",
        executor="lane",
        target_host="cedar",
        requires={"gpu": 2},
        params={"target_node": "ignored", "lane": "code", "model": "example"},
        data={
            "adapter": "codex_exec",
            "size": {"name": "atoms", "value": 10},
            "footprint_req": 50,
            "job_type": "ignored",
            "requires_dropped": ["gpu"],
            "attempts": 9,
        },
    )
    assert gates._meta(run) == {
        "job_type": "demo",
        "executor": "lane",
        "requires": {"gpu": 2},
        "params": {"target_node": "cedar", "lane": "code", "model": "example"},
        "adapter": "codex_exec",
        "size": {"name": "atoms", "value": 10},
        "footprint_req": 50,
    }
    assert gates._meta(replace(run, target_host=None))["params"]["target_node"] is None
