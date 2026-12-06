"""Run-backed worker doors refuse writes to legacy job rows."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from precis import jobapi, jobrun, liveness
from precis.content import bind
from precis.jobrun import Holder
from precis.store import Store
from precis.store._resource_slots_ops import reserve_resource_slots
from precis.store.types import Tag
from precis.testing import jobrun as fixtures
from precis.utils import job_footprint
from precis.utils.container_limits import KILLED_FOR_MEMORY
from precis.utils.job_bubble import ORPHAN_RETRY_CAP, bubble_job_failure
from precis.workers import run_state
from precis.workers._mint import job_mint_marks, mint_background_job, mint_job_once
from precis.workers.executors import _common as common

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection


@pytest.mark.parametrize(
    ("value", "expected"), [(None, False), ("", False), ("1", True)]
)
def test_switch(
    monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool
) -> None:
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    if value is None:
        monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    else:
        monkeypatch.setenv("PRECIS_JOB_RUN", value)
    assert jobapi.on_run() is expected


def test_switch_refuses_other_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_JOB_RUN", "0")
    with pytest.raises(ValueError, match='PRECIS_JOB_RUN.*"1".*""'):
        jobapi.on_run()


def test_switch_refuses_to_turn_on_while_a_stand_in_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {"stand_in": "its replacement"})
    with pytest.raises(RuntimeError, match="stand_in"):
        jobapi.on_run()
    monkeypatch.setenv("PRECIS_JOB_RUN", "")
    assert jobapi.on_run() is False


def test_the_open_stand_ins_are_the_listed_ones() -> None:
    # Each entry leaves in the run that replaces its stand-in; this list
    # changes with it, so the switch cannot open by an entry going missing.
    assert set(jobapi.SWITCH_BLOCKERS) == {"build_holds"}


@pytest.mark.db
def test_trigger_rejects_job_update_and_status(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    monkeypatch.setenv("PRECIS_JOB_RUN", "")
    old = store.insert_ref(kind="job", slug=None, title="old job", conn=conn)
    conn.commit()
    request.getfixturevalue("job_run_enabled")
    assert jobapi.get(conn, old.id) is None
    assert jobapi.runs(conn, jobapi.Where(ids=[old.id])) == []
    assert jobapi.count(conn, jobapi.Where(ids=[old.id]))[0].n == 0
    with pytest.raises(psycopg.errors.RaiseException, match="legacy job write refused"):
        with conn.transaction():
            store.update_ref(old.id, title="forbidden", conn=conn)
    with pytest.raises(
        psycopg.errors.RaiseException, match="legacy job STATUS write refused"
    ):
        with conn.transaction():
            store.add_tag(
                old.id, Tag.closed("STATUS", "running"), set_by="system", conn=conn
            )


@pytest.fixture
def worker_holder(monkeypatch: pytest.MonkeyPatch) -> Holder:
    holder = Holder("maple", "worker-test", "test-boot")
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (holder.boot, holder.process, holder.host)
    )
    return holder


def _mint(store: Store, conn: psycopg.Connection[Any], **kwargs: Any) -> jobrun.Run:
    result = mint_background_job(
        store,
        conn=conn,
        job_type="swap-test",
        executor="test",
        title="test job",
        **kwargs,
    )
    assert isinstance(result, jobrun.Run)
    return result


def _get(conn: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(conn, number)
    assert run is not None
    return run


def _take(
    store: Store,
    conn: psycopg.Connection[Any],
    holder: Holder,
    *,
    reserve: bool = True,
    **kwargs: Any,
) -> jobrun.Run:
    run = _mint(store, conn, **kwargs)
    if reserve:
        assert reserve_resource_slots(conn, holder.host, {"gpu": 1})
    taken = jobrun.take(
        conn,
        run.id,
        holder,
        timedelta(minutes=5),
        reserved={"host": holder.host, "slots": {"gpu": 1}} if reserve else None,
    )
    assert taken is not None
    return taken


def _free(store: Store) -> int:
    return next(
        s.free for s in store.resource_slots_for_host("maple") if s.resource == "gpu"
    )


@pytest.mark.db
@pytest.mark.usefixtures("job_run_enabled")
class TestRunSwap:
    def test_reads(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        worker_holder: Holder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        run = _mint(store, conn)
        jobrun.event(conn, run.id, "job.event", jobapi.WORKER_ACTOR, {"text": "hello"})
        where = jobapi.Where(ids=[run.id])
        for read in (jobapi.get, jobapi.hold, jobapi.try_hold):
            assert read(conn, run.id) == run
            assert read(conn, -1) is None
        assert jobapi.runs(conn, where, order="queue", limit=1) == [run]
        assert jobapi.pick(conn, where, limit=1) == [run]
        assert [(g.key, g.n) for g in jobapi.count(conn, where, by=("state",))] == [
            (("queued",), 1)
        ]
        events = jobapi.history(conn, [run.id], names=["job.event"], newest=1)
        assert [(e.run, e.event, e.actor, e.payload) for e in events] == [
            (run.id, "job.event", "worker", {"text": "hello"})
        ]
        assert jobapi.footprints(conn, "swap-test") == []
        assert jobrun.take(conn, run.id, worker_holder, timedelta(minutes=5))
        monkeypatch.setattr(
            job_footprint, "take", lambda _: {"ru_maxrss_mb": 64, "cpu_s": 2}
        )
        assert run_state.finish(store, run.id, "succeeded", conn=conn)
        sample = jobapi.footprints(conn, "swap-test")
        assert len(sample) == 1
        assert (sample[0].job_type, sample[0].n, sample[0].p95) == ("swap-test", 1, 64)
        conn.commit()
        assert store.count_refs(kind="job") == 0

    def test_mint_fields_and_once(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
    ) -> None:
        conn = job_store_connection
        parent = bind(conn, actor="worker").put("memory", title="parent")
        run = _mint(
            store,
            conn,
            params={"target_node": "maple", "pass": "scan"},
            parent_id=parent.id,
            prio=3,
            idem_key="swap:first",
            meta_extra={
                "requires": {"gpu": 1},
                "dispatched_from_todo": parent.id,
                "custom": 7,
            },
        )
        assert (run.job_type, run.executor, run.created_by) == (
            "swap-test",
            "test",
            "worker",
        )
        assert (run.origin, run.prio, run.idem_key, run.parent) == (
            "recurring",
            3,
            "swap:first",
            parent.id,
        )
        assert (run.target_host, run.requires, run.share_key) == (
            "maple",
            {"gpu": 1},
            "swap-test:scan",
        )
        assert run.params == {"target_node": "maple", "pass": "scan"}
        assert run.data == {
            "title": "test job",
            "dispatched_from_todo": parent.id,
            "custom": 7,
        }
        assert run.record is None
        kwargs: dict[str, Any] = dict(
            conn=conn,
            job_type="swap-test",
            executor="test",
            title="once",
            idem_key="swap:once",
        )
        number, reused = mint_job_once(store, **kwargs)
        assert reused is False
        assert mint_job_once(store, **kwargs) == (number, True)
        assert run_state.cancel(store, number, conn=conn) == "cancelled"
        replacement, reused = mint_job_once(store, **kwargs)
        assert replacement != number and reused is False
        conn.commit()
        assert store.count_refs(kind="job") == 0

    @pytest.mark.parametrize("once", [False, True])
    def test_waiting_mint_refused(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        once: bool,
    ) -> None:
        conn = job_store_connection
        mint = mint_job_once if once else mint_background_job
        with pytest.raises(NotImplementedError, match="mint in a waiting state"):
            mint(
                store,
                conn=conn,
                job_type="swap-test",
                executor="test",
                title="waiting",
                idem_key="waiting",
                status="waiting_time",
                meta_extra={"wake_when": {"kind": "at_time", "payload": {"ts": 123}}},
            )
        assert jobapi.count(conn, jobapi.Where())[0].n == 0

    def test_core_mint_marks(
        self,
        job_store_connection: psycopg.Connection[Any],
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor="worker")
        parent = content.put("memory", title="parent", data={"task_class": "research"})
        target = content.put("memory", title="target", data={"task_class": "review"})
        marks = job_mint_marks(
            conn, job_type="run_slice", parent_id=parent.id, params={"effort": 3}
        )
        assert marks["share_key"] == "research"
        assert marks["size"] == {"name": "effort", "value": 3}
        assert "task_kind" not in marks and "consequence" not in marks
        assert (
            job_mint_marks(
                conn,
                job_type="run_slice",
                parent_id=parent.id,
                params={"todo_id": target.id},
            )["share_key"]
            == "review"
        )

    @pytest.mark.parametrize(
        "operation", ["finish", "give_back", "park", "wake", "close", "cancel"]
    )
    @pytest.mark.parametrize("owned", [False, True])
    def test_state_transitions_refund(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        worker_holder: Holder,
        operation: str,
        owned: bool,
    ) -> None:
        conn = job_store_connection
        store.sync_host_resource_slots("maple", {"gpu": 1})
        run = _take(store, conn, worker_holder)
        if operation == "wake":
            assert run_state.park(store, run.id, "waiting_children", conn=conn)
        conn.commit()
        assert _free(store) == (1 if operation == "wake" else 0)
        due = int((datetime.now(UTC) + timedelta(minutes=3)).timestamp())
        with nullcontext(None if owned else conn) as passed:
            if operation == "finish":
                assert run_state.finish(
                    store,
                    run.id,
                    "failed",
                    error="test error",
                    summary="test summary",
                    conn=passed,
                )
            elif operation == "give_back":
                assert run_state.give_back(store, run.id, conn=passed)
            elif operation == "park":
                assert run_state.park(
                    store,
                    run.id,
                    "waiting_time",
                    wake={"kind": "at_time", "payload": {"ts": due}},
                    conn=passed,
                )
            elif operation == "wake":
                assert run_state.wake(store, run.id, conn=passed)
            elif operation == "close":
                assert (
                    run_state.close(
                        store,
                        run.id,
                        "cancelled",
                        expect=["queued"],
                        force=True,
                        conn=passed,
                    )
                    is False
                )
                assert run_state.close(
                    store,
                    run.id,
                    "cancelled",
                    error="closed",
                    expect=["running"],
                    force=True,
                    conn=passed,
                )
            else:
                assert (
                    run_state.cancel(store, run.id, conn=passed) == "cancel_requested"
                )
                assert run_state.finish(store, run.id, "cancelled", conn=passed)
        conn.commit()
        row = _get(conn, run.id)
        assert (
            row.state
            == {
                "finish": "failed",
                "give_back": "yielded",
                "park": "waiting_time",
                "wake": "queued",
                "close": "cancelled",
                "cancel": "cancelled",
            }[operation]
        )
        assert row.reserved is None
        if operation == "finish":
            assert (row.error, row.summary) == ("test error", "test summary")
        if operation == "park":
            assert row.due_at == datetime.fromtimestamp(due, UTC)
            assert row.wake == {"kind": "at_time", "payload": {"ts": due}}
        conn.commit()
        assert _free(store) == 1

    @pytest.mark.parametrize("operation", ["finish", "give_back", "park"])
    def test_held_transitions_refuse_wrong_holder(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        worker_holder: Holder,
        operation: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        store.sync_host_resource_slots("maple", {"gpu": 1})
        run = _take(store, conn, worker_holder)
        monkeypatch.setattr(
            liveness, "worker_identity", lambda: ("other-boot", "worker-test", "maple")
        )
        transition = getattr(run_state, operation)
        args = (
            ("succeeded",)
            if operation == "finish"
            else (("parked",) if operation == "park" else ())
        )
        assert transition(store, run.id, *args, conn=conn) is False
        assert _get(conn, run.id).reserved == run.reserved
        assert _get(conn, run.id).state == "running"
        conn.commit()
        assert _free(store) == 0

    @pytest.mark.parametrize("operation", ["finish", "give_back", "park"])
    def test_missing_holder_raises(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        operation: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        run = _mint(store, conn)
        monkeypatch.setattr(liveness, "worker_identity", lambda: (None, None, None))
        args = (
            ("failed",)
            if operation == "finish"
            else (("parked",) if operation == "park" else ())
        )
        with pytest.raises(RuntimeError, match="complete worker identity"):
            getattr(run_state, operation)(store, run.id, *args, conn=conn)
        assert _get(conn, run.id).state == "queued"

    def test_data_and_event_writes(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
    ) -> None:
        conn = job_store_connection
        run = _mint(store, conn)
        common.set_meta(conn, run.id, marker="kept", nonfinite=float("inf"))
        assert _get(conn, run.id).data == {"title": "test job", "marker": "kept"}
        for key, owner in jobapi.RUN_COLUMN_KEYS.items():
            before = _get(conn, run.id).data
            with pytest.raises(ValueError, match=key) as raised:
                common.set_meta(conn, run.id, untouched=True, **{key: "bad"})
            assert owner in str(raised.value)
            assert _get(conn, run.id).data == before
        for kind in ("job_event", "job_summary", "job_result"):
            common.append_chunk(store, run.id, kind, kind, conn=conn)
        events = jobapi.history(
            conn, [run.id], names=["job.event", "job.summary", "job.result"]
        )
        assert [(e.event, e.actor, e.payload) for e in events] == [
            (kind.replace("_", "."), "worker", {"text": kind})
            for kind in ("job_event", "job_summary", "job_result")
        ]
        assert common.current_status(conn, run.id) == "queued"
        assert common.current_status(conn, -1) is None
        assert common.is_cancel_requested(conn, run.id) is False
        assert common.is_cancel_requested(conn, -1) is True

    def test_release_and_yield(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        worker_holder: Holder,
    ) -> None:
        conn = job_store_connection
        store.sync_host_resource_slots("maple", {"gpu": 1})
        run = _take(store, conn, worker_holder)
        common.release_job_reservation(conn, run.id)
        assert _get(conn, run.id).reserved == run.reserved
        conn.commit()
        assert _free(store) == 0
        assert common.yield_claim(store, run.id, meta_updates={"slice": 1}) is None
        row = _get(conn, run.id)
        assert (row.state, row.reserved, row.lease_until, row.data["slice"]) == (
            "yielded",
            None,
            None,
            1,
        )
        conn.commit()
        assert _free(store) == 1
        assert common.yield_claim(store, run.id) == "yielded"

    def test_park_until_clears_submit_intent(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        worker_holder: Holder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        store.sync_host_resource_slots("maple", {"gpu": 1})
        run = _take(
            store,
            conn,
            worker_holder,
            params={"target_node": "maple"},
            meta_extra={
                "submit_attempt": "attempt",
                "submit_started_at": "now",
                "submit_host": "maple",
            },
        )
        monkeypatch.setenv("PRECIS_NODE", "maple")
        at = datetime.now(UTC) + timedelta(hours=1)
        assert common.park_job_until(
            store,
            conn,
            run.id,
            at,
            "pause",
            submit_attempt="attempt",
            temporary_submit_pin=True,
        )
        row = _get(conn, run.id)
        assert row.state == "waiting_time" and row.reserved is None
        assert row.due_at == datetime.fromtimestamp(int(at.timestamp()), UTC)
        assert row.target_host is None
        assert row.data == {"title": "test job", "pause_parks": 1}
        conn.commit()
        assert _free(store) == 1

    def test_memory_kill_yields_then_parks(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        worker_holder: Holder,
    ) -> None:
        conn = job_store_connection
        store.sync_host_resource_slots("maple", {"gpu": 1})
        run = _take(
            store, conn, worker_holder, meta_extra={"outcome": KILLED_FOR_MEMORY}
        )
        assert jobrun.handle_set(conn, run.id, worker_holder, {"id": "compute"})
        assert common.handle_memory_kill(store, run.id, cap_mb=100, conn=conn)
        row = _get(conn, run.id)
        assert (row.state, row.reserved, row.lease_until, row.handle_open) == (
            "yielded",
            None,
            None,
            False,
        )
        assert row.data["killed_memory_flag"] is True
        assert row.data["footprint_req"] == 150
        assert len(row.data["killed_memory"]) == 1
        assert "outcome" not in row.data
        assert common.handle_memory_kill(store, run.id, conn=conn) is False
        conn.commit()
        assert _free(store) == 1
        assert reserve_resource_slots(conn, worker_holder.host, {"gpu": 1})
        assert jobrun.take(
            conn,
            run.id,
            worker_holder,
            timedelta(minutes=5),
            reserved={"host": "maple", "slots": {"gpu": 1}},
        )
        common.set_meta(conn, run.id, outcome=KILLED_FOR_MEMORY)
        assert common.handle_memory_kill(store, run.id, conn=conn)
        row = _get(conn, run.id)
        assert (row.state, row.reserved, row.data["park_reason"]) == (
            "parked",
            None,
            "memory",
        )
        assert len(row.data["killed_memory"]) == 2
        triage = jobapi.runs(conn, jobapi.Where(job_type="memory_triage"))
        assert len(triage) == 1 and triage[0].params == {"job_id": run.id}
        conn.commit()
        assert _free(store) == 1

    def test_record_failure_and_parent_bubble(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        worker_holder: Holder,
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor="worker")
        parent = content.put("memory", title="parent")
        run = _take(store, conn, worker_holder, reserve=False, parent_id=parent.id)
        common.record_failure(
            store, run.id, "failed test", gripe_rollback=None, conn=conn
        )
        assert (_get(conn, run.id).state, _get(conn, run.id).error) == (
            "failed",
            "failed test",
        )
        assert f"child-failed:{run.id}" in content.get(parent.id)[0].tags

    def test_infra_bubble_is_bounded(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
    ) -> None:
        conn = job_store_connection
        content = bind(conn, actor="worker")
        parent = content.put("memory", title="parent")
        for count in range(1, ORPHAN_RETRY_CAP + 1):
            run = _mint(
                store, conn, parent_id=parent.id, meta_extra={"failure_class": "infra"}
            )
            bubble_job_failure(store, run.id, conn=conn)
            row = content.get(parent.id)[0]
            assert isinstance(row.data, dict)
            assert row.data["orphan_retry_count"] == count
            assert (f"child-failed:{run.id}" in row.tags) is (count == ORPHAN_RETRY_CAP)
        assert "halt:orphan-retry-cap" in content.get(parent.id)[0].tags

    def test_trigger_rejects_job_insert(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
    ) -> None:
        conn = job_store_connection
        with conn.transaction():
            with pytest.raises(
                psycopg.errors.RaiseException, match="legacy job write refused"
            ):
                with conn.transaction():
                    store.insert_ref(
                        kind="job", slug=None, title="forbidden", conn=conn
                    )
        conn.commit()
        assert store.count_refs(kind="job") == 0
