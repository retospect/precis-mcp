"""Dispatch results commit with successful runs; content blocks own transactions."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, Mock

import psycopg
import pytest
from mcp_dispatch_pg import Record

from precis import jobapi, jobrun, liveness
from precis.content import bind
from precis.store import Store
from precis.testing import jobrun as fixtures
from precis.workers import job_types, run_state
from precis.workers.executors import claude_inproc, coordinator, job_inproc
from precis.workers.executors._context import DispatchContext
from precis.workers.executors._yield import Done
from precis.workers.job_types import JobTypeSpec

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
HOLDER = jobrun.Holder("maple", "worker", "first")
OTHER = jobrun.Holder("maple", "worker", "second")
LEASE = timedelta(minutes=5)


@pytest.fixture
def worker_setup(job_run_enabled: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    monkeypatch.setattr(claude_inproc.job_footprint, "take", lambda _: {})


@pytest.fixture
def parent_record(store: Store, job_store_connection: psycopg.Connection[Any]) -> int:
    content = bind(job_store_connection, actor=jobapi.WORKER_ACTOR)
    parent = content.put("memory", title="Result parent", text="Parent body")
    job_store_connection.commit()
    return parent.id


def _held_context(
    store: Store,
    conn: psycopg.Connection[Any],
    executor: str = "claude_inproc",
    *,
    thing: bool = False,
) -> DispatchContext:
    number, created = jobrun.put(
        conn,
        "result-tools",
        executor,
        jobapi.WORKER_ACTOR,
        origin="agent" if thing else "background",
        thing=thing,
        # The module takes a title only for a run that has a thing.
        title="Result job" if thing else None,
    )
    assert created
    run = jobrun.take(conn, number, HOLDER, LEASE)
    assert run is not None
    conn.commit()
    return claude_inproc._build_dispatch_context(
        store, number, "Result job", jobapi.run_meta(run)
    )


def _results(conn: psycopg.Connection[Any], parent: int) -> list[Record]:
    records = bind(conn, actor=jobapi.WORKER_ACTOR).find(
        types="job_result", under=parent
    )
    assert isinstance(records, list)
    return records


def _run(conn: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(conn, number)
    assert run is not None
    return run


@pytest.mark.db
@pytest.mark.usefixtures("worker_setup")
class TestRunTools:
    @pytest.mark.parametrize(
        "ending", ["status", "plugin", "coordinator", "job_inproc"]
    )
    def test_two_results_appear_only_when_the_dispatch_succeeds(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        parent_record: int,
        monkeypatch: pytest.MonkeyPatch,
        ending: str,
    ) -> None:
        conn = job_store_connection

        def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> Done | None:
            assert ctx.result is not None
            assert (
                ctx.result(
                    "job_result", title="First", text="First body", under=parent_record
                )
                is None
            )
            assert (
                ctx.result(
                    "job_result",
                    title="Second",
                    text="Second body",
                    data={"value": 2},
                    under=parent_record,
                )
                is None
            )
            assert _results(conn, parent_record) == []
            if ending == "status":
                ctx.set_status("succeeded")
            if ending == "coordinator":
                return Done("Completed")
            return None

        spec = JobTypeSpec(
            name="result-tools",
            params_schema={"type": "object"},
            compatible_executors=frozenset(
                {"claude_inproc", "coordinator", "job_inproc"}
            ),
            requires=frozenset(),
            description="Result writer",
            dispatch=dispatch,
        )
        monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)
        executor = (
            ending if ending in {"coordinator", "job_inproc"} else "claude_inproc"
        )
        ctx = _held_context(store, conn, executor)
        if ending == "coordinator":
            coordinator._run_one(ctx)
        elif ending == "job_inproc":
            job_inproc._dispatch_one(ctx)
        else:
            claude_inproc._run_one(ctx)

        assert _run(conn, ctx.ref_id).state == "succeeded"
        records = _results(conn, parent_record)
        assert all(
            record.root == parent_record and record.created_by == jobapi.WORKER_ACTOR
            for record in records
        )
        assert {record.title: record.text for record in records} == {
            "First": "First body",
            "Second": "Second body",
        }
        assert next(record for record in records if record.title == "Second").data == {
            "value": 2
        }

    @pytest.mark.parametrize("state", ["failed", "cancelled", "timed-out", "yielded"])
    def test_unsuccessful_or_given_back_run_writes_no_results(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        parent_record: int,
        state: str,
    ) -> None:
        conn = job_store_connection
        ctx = _held_context(store, conn)
        assert ctx.result is not None
        ctx.result("job_result", text="Discarded", under=parent_record)
        if state == "yielded":
            assert run_state.give_back(store, ctx.ref_id)
        else:
            # Passing the queue also pins the transition layer's state filter.
            assert run_state.finish(
                store, ctx.ref_id, state, results=ctx.pending_results
            )
        claude_inproc._finalize_plugin_dispatch(store, ctx.ref_id, ctx=ctx)
        assert _run(conn, ctx.ref_id).state == state
        assert _results(conn, parent_record) == []

    def test_coordinator_failure_ignores_the_queue(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        parent_record: int,
    ) -> None:
        conn = job_store_connection
        ctx = _held_context(store, conn, "coordinator")
        assert ctx.result is not None
        ctx.result("job_result", text="Discarded", under=parent_record)
        coordinator._persist_dispatch_result(
            store, ctx.ref_id, Done("Failed", success=False), ctx=ctx
        )
        assert _run(conn, ctx.ref_id).state == "failed"
        assert _results(conn, parent_record) == []

    def test_another_holder_prevents_results_and_finish(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        parent_record: int,
    ) -> None:
        conn = job_store_connection
        ctx = _held_context(store, conn)
        assert ctx.result is not None
        ctx.result("job_result", text="Stale", under=parent_record)
        assert jobrun.yield_run(conn, ctx.ref_id, HOLDER)
        assert jobrun.take(conn, ctx.ref_id, OTHER, LEASE) is not None
        conn.commit()
        assert not run_state.finish(
            store, ctx.ref_id, "succeeded", results=ctx.pending_results
        )
        assert _results(conn, parent_record) == []
        assert _run(conn, ctx.ref_id).claimed_by == OTHER

    @pytest.mark.parametrize("outcome", ["refused", "raised"])
    def test_results_roll_back_if_finish_rejects_them_after_writing(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        parent_record: int,
        monkeypatch: pytest.MonkeyPatch,
        outcome: str,
    ) -> None:
        conn = job_store_connection
        ctx = _held_context(store, conn)
        assert ctx.result is not None
        ctx.result("job_result", text="First", under=parent_record)
        ctx.result("job_result", text="Second", under=parent_record)

        def reject(active: psycopg.Connection[Any], *args: Any) -> bool:
            assert len(_results(active, parent_record)) == 2
            if outcome == "raised":
                raise RuntimeError("finish failed")
            return False

        monkeypatch.setattr(jobrun, "finish", reject)
        with store.tx() as active:
            if outcome == "raised":
                with pytest.raises(RuntimeError, match="finish failed"):
                    run_state.finish(
                        store,
                        ctx.ref_id,
                        "succeeded",
                        results=ctx.pending_results,
                        conn=active,
                    )
            else:
                assert not run_state.finish(
                    store,
                    ctx.ref_id,
                    "succeeded",
                    results=ctx.pending_results,
                    conn=active,
                )
            assert _results(active, parent_record) == []
        assert _results(conn, parent_record) == []
        assert _run(conn, ctx.ref_id).state == "running"

    def test_missing_under_raises_in_the_dispatcher_and_fails_the_run(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        called: list[bool] = []

        def dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
            assert ctx.result is not None
            with pytest.raises(ValueError, match="under"):
                ctx.result("job_result", text="No parent")
            called.append(True)
            assert ctx.pending_results == []
            # Leave the exception to the executor on the next call.
            ctx.result("job_result", text="Still no parent")

        spec = JobTypeSpec(
            name="result-tools",
            params_schema={"type": "object"},
            compatible_executors=frozenset({"claude_inproc"}),
            requires=frozenset(),
            description="Missing result parent",
            dispatch=dispatch,
        )
        monkeypatch.setitem(job_types._REGISTRY, spec.name, spec)
        ctx = _held_context(store, conn)
        assert _run(conn, ctx.ref_id).record is None
        assert not claude_inproc._run_job_safe(ctx)
        assert called == [True]
        run = _run(conn, ctx.ref_id)
        assert run.state == "failed" and "under" in (run.error or "")

    def test_a_run_with_a_thing_defaults_under_to_its_record(
        self, store: Store, job_store_connection: psycopg.Connection[Any]
    ) -> None:
        conn = job_store_connection
        ctx = _held_context(store, conn, thing=True)
        record = _run(conn, ctx.ref_id).record
        assert record is not None and ctx.result is not None
        ctx.result("job_result", text="Default parent")
        assert _results(conn, record) == []
        ctx.set_status("succeeded")
        assert [result.text for result in _results(conn, record)] == ["Default parent"]

    def test_content_blocks_commit_and_roll_back_independently_of_the_run(
        self,
        store: Store,
        job_store_connection: psycopg.Connection[Any],
        parent_record: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        conn = job_store_connection
        ctx = _held_context(store, conn)
        assert ctx.content is not None
        import precis.content

        binding = Mock(wraps=precis.content.bind)
        monkeypatch.setattr(precis.content, "bind", binding)
        with ctx.content() as content:
            assert content.get(parent_record)[0].title == "Result parent"
            content.state(parent_record, "job.result-tools", {"complete": True})
        assert binding.call_args.kwargs == {"actor": jobapi.WORKER_ACTOR}
        assert bind(conn, actor=jobapi.WORKER_ACTOR).get(parent_record)[0].state[
            "job.result-tools"
        ] == {"complete": True}
        with pytest.raises(RuntimeError, match="abort"):
            with ctx.content() as content:
                content.state(parent_record, "job.result-tools", {"complete": False})
                raise RuntimeError("abort")
        assert bind(conn, actor=jobapi.WORKER_ACTOR).get(parent_record)[0].state[
            "job.result-tools"
        ] == {"complete": True}
        assert _run(conn, ctx.ref_id).state == "running"


def test_legacy_result_appends_a_piece_immediately_and_content_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    append = Mock()
    monkeypatch.setattr(claude_inproc, "_append_chunk", append)
    store = MagicMock()
    conn = store.pool.connection.return_value.__enter__.return_value
    ctx = claude_inproc._build_dispatch_context(store, 7, "Legacy job", {})
    assert ctx.result is not None and ctx.content is None
    assert ctx.result("job_result", text="Immediate") is None
    append.assert_called_once_with(store, 7, "job_result", "Immediate", conn=conn)
    assert ctx.pending_results == []
