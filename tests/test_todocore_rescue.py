"""Signature rescue uses core records, comments and links in one transaction."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content

from precis import jobapi, jobrun
from precis.principal import worker_comment_meta
from precis.store import Store
from precis.testing.jobrun import job_run_enabled as job_run_enabled
from precis.testing.jobrun import job_store_connection as job_store_connection
from precis.testing.jobrun import seed_actor
from precis.todocore import comments, read, write
from precis.utils.job_bubble import bubble_job_failure
from precis.workers import factory_rescue as rescue
from precis.workers.job_types import plan_dispatch as tick
from tests.test_todocore_tick_writes import content as content


@pytest.fixture
def rescue_content(
    content: Content, store: Store, monkeypatch: pytest.MonkeyPatch
) -> Content:
    monkeypatch.setattr(tick, "read_only_reason", lambda store: None)
    monkeypatch.setattr(
        store, "fetch_refs_by_ids", Mock(side_effect=AssertionError("old refs read"))
    )
    return content


def _evidence() -> rescue.RescueEvidence:
    return rescue.RescueEvidence(
        step="run_slice", error_line="build failed", log_tail="build failed"
    )


def _related(content: Content, node: int) -> list[set[int | None]]:
    return [{link.src, link.dst} for link in content.links(node, types="related-to")]


def test_core_nodes_with_one_signature_share_one_gripe(
    store: Store, rescue_content: Content, caplog: pytest.LogCaptureFixture
) -> None:
    content = rescue_content
    nodes = [content.put("todo", title=f"slice {index}") for index in range(4)]
    evidence = _evidence()
    results = [
        rescue.enter_rescue(store, node.id, "builder", evidence) for node in nodes
    ]
    gripes = content.find(types="gripe")
    assert isinstance(gripes, list)
    [gripe] = gripes
    assert all(result.gripe_id == gripe.id and result.tagged for result in results)
    assert sum(result.gripe_created for result in results) == 1
    assert {"STATUS:open", "origin:factory-rescue"} <= set(gripe.tags)
    assert f"rescue-sig:{rescue._sig_key('builder', evidence)[1]}" in gripe.tags
    assert "fix:code" not in gripe.tags and "cluster:dark-factory" not in gripe.tags
    assert not isinstance(gripe.data, dict) or gripe.data.get("filed_by") is None
    assert "first node:" in (gripe.text or "")
    for node in nodes:
        row = read.one(content, node.id)
        assert row is not None and row.tags == ["rescue:builder"]
        assert _related(content, node.id) == [{node.id, gripe.id}]
        [piece] = comments.pieces(content, node.id, "todo_comment")
        assert piece.text == rescue._evidence_comment("builder", evidence)
        assert piece.data == worker_comment_meta()
    notes = comments.pieces(content, gripe.id, "gripe_comment")
    assert len(notes) == len(nodes) - 1
    assert all(
        f"td{node.id}" in (piece.text or "")
        for node, piece in zip(nodes[1:], notes, strict=True)
    )
    warnings = [record.getMessage() for record in caplog.records]
    assert warnings == [
        f"factory_rescue: td{node.id} -> builder (gripe {gripe.id}, "
        f"{'filed' if index == 0 else 'found'})"
        for index, node in enumerate(nodes)
    ]


@pytest.mark.usefixtures("job_run_enabled")
@pytest.mark.parametrize("status", ["failed", "timed-out"])
@pytest.mark.parametrize(
    "tagged, stamped", [(True, True), (True, False), (False, True)]
)
def test_core_transient_park_reads_the_newest_failed_child_run(
    store: Store,
    rescue_content: Content,
    job_store_connection: psycopg.Connection[Any],
    status: str,
    tagged: bool,
    stamped: bool,
) -> None:
    content = rescue_content
    conn = job_store_connection
    seed_actor(conn, jobapi.WORKER_ACTOR)
    now = datetime.now(UTC)
    root = content.put("todo", title="root", tags=["plan-root"])
    node = content.put("todo", title="parked task", parent=root.id)
    other = content.put("todo", title="other task", parent=root.id)

    def ended(parent: int, state: str, retry: datetime | None) -> int:
        number, _ = jobrun.put(
            conn,
            "run_slice",
            "ssh_node",
            jobapi.WORKER_ACTOR,
            parent=parent,
            data={"retry_after": retry.isoformat()} if retry is not None else {},
        )
        assert jobrun.close(conn, number, state)
        return number

    ended(node.id, "failed", now + timedelta(hours=5))
    wake = now + timedelta(minutes=40)
    failed = ended(node.id, status, wake if stamped else None)
    if tagged:
        bubble_job_failure(store, failed, conn=conn)
    # Neither a newer successful run nor another parent's failure names this park.
    ended(node.id, "succeeded", now + timedelta(hours=8))
    ended(other.id, "failed", now + timedelta(hours=9))
    loaded = tick._load_core(store, roots=[root.id])
    task = loaded.nodes[node.id]
    assert rescue._transient_park(task, loaded.jobs(task)) == (
        (wake, f"retry_after on jo{failed}") if tagged and stamped else None
    )
    assert rescue._dispatcher_hold(now, loaded, task, loaded.jobs(task)) == (
        (wake, f"retry_after on jo{failed}") if tagged and stamped else None
    )


def test_core_rescue_repeated_on_a_node_writes_nothing(
    store: Store, rescue_content: Content
) -> None:
    content = rescue_content
    node = content.put("todo", title="task")
    first = rescue.enter_rescue(store, node.id, "builder", _evidence())
    assert first.gripe_id is not None
    before = content.history(node.id)
    for cls in ("builder", "review"):
        result = rescue.enter_rescue(store, node.id, cls, _evidence())
        assert (
            not result.tagged and result.skipped == "already in rescue (rescue:builder)"
        )
    assert content.history(node.id) == before
    assert content.find(types="gripe", count=True) == 1
    assert len(comments.pieces(content, node.id, "todo_comment")) == 1
    assert comments.pieces(content, first.gripe_id, "gripe_comment") == []


def test_core_plan_root_rescue_never_links_the_signature_gripe(
    store: Store, rescue_content: Content
) -> None:
    content = rescue_content
    root = content.put("todo", title="root", tags=["plan-root"])
    result = rescue.enter_rescue(store, root.id, "stalled", _evidence())
    assert result.tagged and result.gripe_id is not None
    assert _related(content, root.id) == []
    row = read.one(content, result.gripe_id)
    assert row is not None and "cluster:dark-factory" in row.tags
    assert len(comments.pieces(content, root.id, "todo_comment")) == 1


def test_core_gripe_intake_rescue_uses_the_node_as_its_signature(
    store: Store, rescue_content: Content
) -> None:
    content = rescue_content
    gripe = content.put("gripe", title="intake failed", tags=["STATUS:open"])
    result = rescue.enter_rescue(store, gripe.id, "intake", _evidence())
    assert result.tagged and not result.gripe_created and result.gripe_id == gripe.id
    assert content.find(types="gripe", count=True) == 1
    assert _related(content, gripe.id) == []
    row = read.one(content, gripe.id)
    assert row is not None and set(row.tags) == {"STATUS:open", "rescue:intake"}
    [piece] = comments.pieces(content, gripe.id, "gripe_comment")
    assert piece.text == rescue._evidence_comment("intake", _evidence())


@pytest.mark.parametrize("terminal", rescue._TERMINAL_GRIPES)
def test_core_closed_signature_gripe_is_not_reused(
    store: Store, rescue_content: Content, terminal: str
) -> None:
    content = rescue_content
    first_node = content.put("todo", title="first")
    first = rescue.enter_rescue(store, first_node.id, "builder", _evidence())
    assert first.gripe_id is not None
    content.tag(first.gripe_id, add=[f"STATUS:{terminal}"])
    next_node = content.put("todo", title="next")
    second = rescue.enter_rescue(store, next_node.id, "builder", _evidence())
    assert second.gripe_created and second.gripe_id != first.gripe_id
    assert content.find(types="gripe", count=True) == 2


@pytest.mark.parametrize("status", ["open", "done", "paused"])
def test_core_gate_recheck_skips_stale_or_settled_evidence_without_writes(
    store: Store, rescue_content: Content, status: str
) -> None:
    content = rescue_content
    expected: dict[str, Any] = {"kind": "sha-in-prod", "args": {"sha": "first"}}
    current: dict[str, Any] = (
        {"kind": "sha-in-prod", "args": {"sha": "second"}}
        if status == "open"
        else expected
    )
    node = content.put(
        "todo", title="gate", data={"gate": current}, tags=[f"STATUS:{status}"]
    )
    before = content.history(node.id)
    result = rescue.enter_rescue(
        store, node.id, "stalled", _evidence(), expect_gate=expected
    )
    assert not result.tagged and result.gripe_id is None
    assert result.skipped == (
        "gate spec changed since the read — no rescue"
        if status == "open"
        else f"STATUS:{status} under the lock"
    )
    assert content.history(node.id) == before
    assert comments.pieces(content, node.id, "todo_comment") == []
    assert content.find(types="gripe", count=True) == 0


def test_core_rescue_comment_failure_rolls_back_the_whole_entry(
    store: Store, rescue_content: Content, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = rescue_content
    node = content.put("todo", title="task", tags=["STATUS:open"])
    before = content.history(node.id)

    def fail_comment(*args: Any, **kwargs: Any) -> None:
        # Fail after the other writes, so a partial rollback would be visible.
        assert content.find(types="gripe", count=True) == 1
        row = read.one(content, node.id)
        assert row is not None and "rescue:builder" in row.tags
        assert len(_related(content, node.id)) == 1
        raise RuntimeError("comment append failed")

    with monkeypatch.context() as broken:
        broken.setattr(write, "append_comment", fail_comment)
        with pytest.raises(RuntimeError, match="comment append failed"):
            rescue.enter_rescue(store, node.id, "builder", _evidence())
    row = read.one(content, node.id)
    assert row is not None and row.tags == ["STATUS:open"]
    assert content.history(node.id) == before
    assert content.find(types="gripe", count=True) == 0
    assert _related(content, node.id) == []
    assert comments.pieces(content, node.id, "todo_comment") == []
    assert content.find(types="gripe_comment", count=True) == 0
    retried = rescue.enter_rescue(store, node.id, "builder", _evidence())
    assert retried.tagged and retried.gripe_created and retried.gripe_id is not None
    assert _related(content, node.id) == [{node.id, retried.gripe_id}]
    assert len(comments.pieces(content, node.id, "todo_comment")) == 1


def _bind_concurrent_connections(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Open each concurrent worker's connection with the fixture's exact DSN."""
    dsn = store.dsn
    assert dsn is not None
    monkeypatch.setattr(
        store.pool,
        "connection",
        lambda: psycopg.connect(
            dsn,
            connect_timeout=5,
            options="-clock_timeout=10000 -cstatement_timeout=15000",
        ),
    )


@pytest.mark.usefixtures("rescue_content")
def test_concurrent_node_connections_pass_fixture_dsn_unchanged(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert store.dsn is not None
    seen: list[tuple[str, dict[str, Any]]] = []

    def record_connect(dsn: str, **kwargs: Any) -> Any:
        seen.append((dsn, kwargs))
        return nullcontext()

    _bind_concurrent_connections(store, monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(psycopg, "connect", record_connect)
        for _ in range(4):
            with store.pool.connection():
                pass
    assert [dsn for dsn, _ in seen] == [store.dsn] * 4
    rebuilt_keys = {"host", "port", "dbname", "user", "password"}
    assert all(rebuilt_keys.isdisjoint(kwargs) for _, kwargs in seen)


def test_core_concurrent_nodes_share_one_signature_gripe(
    store: Store,
    rescue_content: Content,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = rescue_content
    nodes = [content.put("todo", title=f"slice {index}").id for index in range(4)]
    content_db.commit()
    _bind_concurrent_connections(store, monkeypatch)
    barrier = threading.Barrier(len(nodes))

    def enter(node: int) -> rescue.RescueResult:
        barrier.wait(timeout=10)
        return rescue.enter_rescue(store, node, "builder", _evidence())

    with ThreadPoolExecutor(max_workers=len(nodes)) as workers:
        futures = [workers.submit(enter, node) for node in nodes]
        results = [future.result(timeout=30) for future in futures]
    assert sum(result.gripe_created for result in results) == 1
    assert all(result.tagged for result in results)
    assert content.find(types="gripe", count=True) == 1
    gripe = results[0].gripe_id
    assert gripe is not None and all(result.gripe_id == gripe for result in results)
    for node in nodes:
        assert _related(content, node) == [{node, gripe}]
        assert len(comments.pieces(content, node, "todo_comment")) == 1
    assert len(comments.pieces(content, gripe, "gripe_comment")) == len(nodes) - 1
