"""Core job mints share the todo transaction and avoid old content tables."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, call

import pytest
from mcp_dispatch_pg import Content
from mcp_dispatch_pg.registry import link_type_put
from psycopg import Connection

from precis import jobapi, jobrun
from precis.content import side
from precis.store import Store
from precis.testing import jobrun as job_fixtures
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.testing.jobrun import job_store_connection as job_store_connection
from precis.todocore import read, write
from precis.utils.job_bubble import bubble_job_failure
from precis.workers import _mint
from precis.workers.claim_pause import paused_parents
from precis.workers.job_types import plan_dispatch as tick
from tests.test_todocore_tick_writes import _node, _poison, tick_core

__all__ = ["tick_core"]


@pytest.fixture
def job_tick_content(
    store: Store,
    job_store_connection: Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> Content:
    """The real job module beside core, with all old store doors poisoned."""
    connection = job_store_connection
    if "todo" not in registry_rows(connection):
        register_type(connection, type="todo", code="td")
    for actor in (write.EVENT_ACTOR, jobapi.WORKER_ACTOR):
        job_fixtures.seed_actor(connection, actor)
    if "blocked-by" not in registry_rows(connection, links=True):
        link_type_put(connection, slug="blocked-by")
    connection.commit()
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr(jobapi, "SWITCH_BLOCKERS", {})
    monkeypatch.setattr(read, "on_core", lambda kind: kind == "todo")
    monkeypatch.setattr(read, "reader", lambda conn: Content(conn, actor=ACTOR))
    monkeypatch.setattr(store.pool, "connection", lambda: nullcontext(connection))
    _poison(store, monkeypatch)
    return Content(connection, actor=ACTOR)


def test_job_score_write_refuses_before_mutating_a_core_record(tick_core: Any) -> None:
    env = tick_core
    row = env.core.put("todo", data={"keep": True})
    job = _node(row.id)
    job.kind = "job"
    with pytest.raises(RuntimeError, match="job scheduling score has no writer"):
        tick._Writer(env.store, False).stamp_meta(job, {"dispatch_score": 100})
    assert job.meta == {}
    assert row.data == {"keep": True}
    env.core.edit.assert_not_called()
    tick._Writer(env.store, True).stamp_meta(job, {"dispatch_score": 100})
    assert job.meta == {"dispatch_score": 100}


def test_core_dispatch_holds_a_build_behind_its_source_gripe(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gripe-fix build reads its source holds on core, as the claim does."""
    from precis.workers.executors import _common

    env = tick_core
    row = env.core.put("todo", title="build", tags=["STATUS:open"])
    node = _node(row.id)
    plan = tick._Plan([node.id], {node.id: node}, {})
    read: list[list[int]] = []

    def holds(conn: Any, ids: list[int]) -> dict[int, str]:
        read.append(list(ids))
        return {row.id: "source gripe gr9 is blocked-by td8 (open)"}

    mint = Mock(side_effect=AssertionError("a held build must not mint"))
    monkeypatch.setattr(_common, "source_holds", holds)
    monkeypatch.setattr(tick, "_resolve_op", lambda n: (tick.DEFAULT_OP, {}))
    monkeypatch.setattr(tick, "_dispatchable", lambda plan, n: True)
    monkeypatch.setattr(tick, "_excluded", lambda plan, n: False)
    monkeypatch.setattr(tick, "_started_slices", lambda *args, **kwargs: {})
    monkeypatch.setattr(tick, "_awaits_brief", lambda *args: None)
    monkeypatch.setattr(tick, "_reland_params", lambda *args: None)
    monkeypatch.setattr(tick, "_mint_job", mint)
    monkeypatch.setattr(tick._lanes, "deny_paths_for", lambda store: ())
    monkeypatch.setattr(tick._governs, "governed_skill_paths", lambda: ())
    result = tick.PassResult(dry_run=False)
    tick._step_dispatch(plan, tick._Writer(env.store, False), result, (), now=env.now)
    assert read == [[row.id]]
    assert "source gripe gr9" in result.dispatch_holds[row.id]
    mint.assert_not_called()


def test_core_todo_refuses_old_job_refs_before_any_access(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tick_core
    node = _node(1)
    node.open_tags[tick.CORE_CHILD_FAILED] = env.now
    mint = Mock(side_effect=AssertionError("mint must not run"))
    band = Mock(side_effect=AssertionError("root must not be read"))
    connection = Mock(side_effect=env.store.pool.connection)
    monkeypatch.setattr(env.store.pool, "connection", connection)
    monkeypatch.setattr(jobapi, "on_run", lambda: False)
    monkeypatch.setattr(_mint, "mint_job_once", mint)
    monkeypatch.setattr(tick, "_root_claim_band", band)
    with pytest.raises(RuntimeError, match="^_mint_job: core todos need job.run$"):
        tick._mint_job(env.store, node, "run_slice", "worker", {})
    mint.assert_not_called()
    band.assert_not_called()
    connection.assert_not_called()
    env.core.tag.assert_not_called()
    assert node.open_tags == {tick.CORE_CHILD_FAILED: env.now}


@pytest.mark.parametrize("reused", [False, True])
def test_core_job_mint_and_events_share_one_transaction(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch, reused: bool
) -> None:
    env = tick_core
    row = env.core.put("todo", title="task", tags=["child-failed", "keep"])
    node = _node(row.id)
    node.open_tags = {
        tick.CORE_CHILD_FAILED: env.now,
        "child-failed:previous": env.now,
        "keep": env.now,
    }
    active = 0
    order: list[str] = []

    @contextmanager
    def transaction() -> Any:
        nonlocal active
        active += 1
        try:
            yield
        finally:
            active -= 1

    def put_run(**kwargs: Any) -> tuple[int, bool]:
        assert active > 0 and kwargs["conn"] is env.connection
        assert kwargs["parent_id"] == node.id
        assert kwargs["idem_key"] == "mint-key"
        assert kwargs["params"] == {"mode": "check"}
        assert kwargs["meta_extra"] == {"plan_root": node.root, "source": "tick"}
        order.append("mint")
        return 2, not reused

    original_tag = env.core.tag.side_effect

    def tag(*args: Any, **kwargs: Any) -> None:
        assert active > 0
        original_tag(*args, **kwargs)
        order.append("tag")

    def todo_event(conn: Any, **kwargs: Any) -> int:
        assert active > 0 and conn is env.connection
        assert kwargs == {
            "record": node.id,
            "actor": write.EVENT_ACTOR,
            "event": "job-minted",
            "payload": {
                "job_id": 2,
                "job_type": "fixture_task",
                "executor": "worker",
            },
        }
        order.append("todo event")
        return 1

    def job_event(conn: Any, run: int, event: str, actor: str, payload: Any) -> int:
        assert active > 0 and conn is env.connection
        assert run == 2 and actor == write.EVENT_ACTOR
        assert (event, payload) in events
        order.append(event)
        return 1

    events = (("routing", {"route": "local"}), ("budget", {"remaining": 1}))
    env.connection.transaction = transaction
    env.core.tag.side_effect = tag
    env.event.side_effect = todo_event
    run_events = Mock(side_effect=job_event)
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    # Keep mint_job_once real: it must select the job.run mint and invert
    # its created flag to the tick's reused flag.
    monkeypatch.setattr(_mint, "_put_run", put_run)
    monkeypatch.setattr(jobrun, "event", run_events)
    result = tick._mint_job(
        env.store,
        node,
        "fixture_task",
        "worker",
        {"mode": "check"},
        idem_key="mint-key",
        meta_extra={"source": "tick"},
        job_events=events,
    )
    assert result == 2 and active == 0
    assert row.tags == ["keep"]
    assert node.open_tags == {"keep": env.now}
    assert order[0] == "mint"
    assert {
        name for c in env.core.tag.call_args_list for name in c.kwargs["remove"]
    } == {"child-failed", tick.CORE_CHILD_FAILED, "child-failed:previous"}
    assert [action for action in order if action != "tag"] == (
        ["mint"] if reused else ["mint", "todo event", "routing", "budget"]
    )
    if reused:
        env.event.assert_not_called()
        run_events.assert_not_called()
    else:
        env.event.assert_called_once()
        assert run_events.call_args_list == [
            call(env.connection, 2, event, write.EVENT_ACTOR, payload)
            for event, payload in events
        ]


@pytest.mark.parametrize("failure", ["todo event", "job event"])
def test_core_job_event_failure_keeps_mint_inside_rollback_scope(
    tick_core: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    env = tick_core
    row = env.core.put("todo", title="task", tags=["child-failed"])
    node = _node(row.id)
    node.open_tags[tick.CORE_CHILD_FAILED] = env.now
    persisted: list[str] = []
    active = False
    rolled_back = False

    @contextmanager
    def transaction() -> Any:
        nonlocal active, rolled_back
        before_tags = list(row.tags)
        before_events = list(persisted)
        active = True
        try:
            yield
        except RuntimeError:
            row.tags = before_tags
            persisted[:] = before_events
            rolled_back = True
            raise
        finally:
            active = False

    def mint(*args: Any, **kwargs: Any) -> tuple[int, bool]:
        assert active and kwargs["conn"] is env.connection
        persisted.append("run")
        return 2, False

    def event(label: str) -> int:
        assert active
        persisted.append(label)
        if failure == label:
            raise RuntimeError(label)
        return 1

    env.connection.transaction = transaction
    env.event.side_effect = lambda *args, **kwargs: event("todo event")
    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    monkeypatch.setattr(_mint, "mint_job_once", mint)
    monkeypatch.setattr(jobrun, "event", lambda *args, **kwargs: event("job event"))
    with pytest.raises(RuntimeError, match=failure):
        tick._mint_job(
            env.store,
            node,
            "fixture_task",
            "worker",
            {},
            job_events=(("routing", {"route": "local"}),),
        )
    assert rolled_back and not active
    assert persisted == [] and row.tags == ["child-failed"]
    assert node.open_tags == {tick.CORE_CHILD_FAILED: env.now}


def test_core_job_mint_persists_run_tags_and_both_event_streams(
    store: Store,
    job_tick_content: Content,
    job_store_connection: Connection[Any],
) -> None:
    content = job_tick_content
    todo = content.put("todo", title="task", tags=["STATUS:open", "child-failed"])
    node = _node(todo.id)
    node.open_tags[tick.CORE_CHILD_FAILED] = node.created_at
    job_store_connection.commit()
    number = tick._mint_job(
        store,
        node,
        "fixture_task",
        "worker",
        {"mode": "check"},
        idem_key="core-job-mint",
        job_events=(("routing", {"route": "local"}),),
    )
    run = jobapi.get(job_store_connection, number)
    assert run is not None
    assert run.parent == todo.id and run.state == "queued"
    assert run.params == {"mode": "check"}
    row = read.one(content, todo.id)
    assert row is not None and row.tags == ["STATUS:open"]
    assert node.open_tags == {}
    events = [
        change for change in content.history(todo.id) if change.event == "job-minted"
    ]
    assert len(events) == 1
    assert events[0].actor == write.EVENT_ACTOR
    assert events[0].payload == {
        "job_id": number,
        "job_type": "fixture_task",
        "executor": "worker",
    }
    run_events = jobapi.history(job_store_connection, [number], names=["routing"])
    assert [(event.actor, event.payload) for event in run_events] == [
        (write.EVENT_ACTOR, {"route": "local"})
    ]


@pytest.mark.parametrize("numbered", [False, True])
@pytest.mark.parametrize("other_hold", [False, True])
def test_core_failed_slice_retry_clears_only_the_failure_hold(
    store: Store,
    job_tick_content: Content,
    job_store_connection: Connection[Any],
    numbered: bool,
    other_hold: bool,
) -> None:
    """A bubbled failure must not pause the replacement minted by the tick."""
    content, conn = job_tick_content, job_store_connection
    todo = content.put("todo", title="task", tags=["STATUS:open"])
    failed, _ = jobrun.put(
        conn, "fixture_task", "worker", jobapi.WORKER_ACTOR, parent=todo.id
    )
    assert jobrun.close(conn, failed, "failed")
    bubble_job_failure(store, failed, conn=conn)
    row = read.one(content, todo.id)
    assert row is not None
    assert set(row.tags) == {"STATUS:open", "child-failed"}
    if numbered:
        # A retry also clears numbered tags left by the earlier run writer.
        content.tag(todo.id, add=[f"child-failed:{failed}"], remove=["child-failed"])
    if other_hold:
        content.tag(todo.id, add=["halt"])
    conn.commit()
    node = tick._load_core(store, [todo.id]).nodes[todo.id]
    number = tick._mint_job(store, node, "fixture_task", "worker", {})
    run = jobapi.get(conn, number)
    assert run is not None
    assert paused_parents(conn, [run]) == ({number} if other_hold else set())
    row = read.one(content, todo.id)
    assert row is not None
    assert set(row.tags) == {"STATUS:open", *(["halt"] if other_hold else [])}


@pytest.mark.parametrize("failure", ["todo event", "job event"])
def test_core_job_event_failure_rolls_back_real_run_and_tag(
    store: Store,
    job_tick_content: Content,
    job_store_connection: Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    content = job_tick_content
    todo = content.put("todo", title="task", tags=["child-failed"])
    node = _node(todo.id)
    node.open_tags[tick.CORE_CHILD_FAILED] = node.created_at
    job_store_connection.commit()
    real_todo_event = side.event_put
    real_job_event = jobrun.event

    def todo_event(*args: Any, **kwargs: Any) -> int:
        number = real_todo_event(*args, **kwargs)
        if failure == "todo event":
            raise RuntimeError(failure)
        return number

    def job_event(*args: Any, **kwargs: Any) -> int:
        number = real_job_event(*args, **kwargs)
        if failure == "job event":
            raise RuntimeError(failure)
        return number

    monkeypatch.setattr(side, "event_put", todo_event)
    monkeypatch.setattr(jobrun, "event", job_event)
    with pytest.raises(RuntimeError, match=failure):
        tick._mint_job(
            store,
            node,
            "fixture_task",
            "worker",
            {},
            idem_key="core-job-rollback",
            job_events=(("routing", {"route": "local"}),),
        )
    assert (
        jobapi.runs(job_store_connection, jobapi.Where(idem_key="core-job-rollback"))
        == []
    )
    row = read.one(content, todo.id)
    assert row is not None and row.tags == ["child-failed"]
    assert not any(change.event == "job-minted" for change in content.history(todo.id))
    assert node.open_tags == {tick.CORE_CHILD_FAILED: node.created_at}


def test_job_text_reads_the_newest_run_event_on_job_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    def history(conn: Any, runs: list[int], *, names: list[str]) -> list[Any]:
        asked.append((runs, names))
        return [
            SimpleNamespace(payload={"text": "first"}),
            SimpleNamespace(payload={"text": " VERDICT: LAND \n"}),
            SimpleNamespace(payload={"text": ""}),
        ]

    monkeypatch.setattr(jobapi, "on_run", lambda: True)
    monkeypatch.setattr(jobapi, "history", history)
    store = SimpleNamespace(
        pool=SimpleNamespace(connection=lambda: nullcontext(object())),
        chunks=None,
    )
    assert tick._job_event_text(store, 9) == "VERDICT: LAND"
    assert tick._job_summary_text(store, 9) == "VERDICT: LAND"
    assert asked == [([9], ["job.event"]), ([9], ["job.summary"])]


def test_pin_stale_resolution_skips_on_core_with_nothing_to_resolve(
    tick_core: Any,
) -> None:
    env = tick_core
    result = tick.PassResult(dry_run=False)
    tick._step_pin_stale(
        tick._Plan([], {}, {}), tick._Writer(env.store, False), result, env.now
    )
    assert result.notes == ["pin-stale alerts: not on core yet, resolution skipped"]
