"""Run pause decisions agree with the application's tag and claim statements."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest

from precis import jobapi
from precis.jobrows.pause import pause_tags
from precis.jobrun import Run
from precis.store import Store
from precis.store._todo_sql import (
    _DOABLE_EXCLUSION_TAGS,
    SERVES_PARENT_WAIT_KEY,
    _doable_exclusion_clause,
)
from precis.store.types import Tag
from precis.todo import TERMINAL_TODO_STATUSES
from precis.workers.claim_pause import paused_parents, paused_records
from precis.workers.executors._common import claim_executor_jobs


def _tag(store: Store, number: int, value: str, namespace: str = "OPEN") -> None:
    tag = Tag.open(value) if namespace == "OPEN" else Tag.closed(namespace, value)
    store.add_tag(number, tag, set_by="agent")


def _parent(store: Store, *tags: str, kind: str = "todo") -> int:
    record = store.insert_ref(kind=kind, slug=None, title="parent", meta={})
    for tag in tags:
        _tag(store, record.id, tag)
    return int(record.id)


def _run(store: Store, parent: int | None = None, *, serves: str | None = None) -> Run:
    meta: dict[str, Any] = {
        "executor": "claude_docker",
        "job_type": "pause_test",
        "params": {},
    }
    if serves is not None:
        meta[SERVES_PARENT_WAIT_KEY] = serves
    record = store.insert_ref(
        kind="job", slug=None, title="job", meta=meta, parent_id=parent
    )
    _tag(store, record.id, "queued", "STATUS")
    with store.pool.connection() as conn:
        run = jobapi.get(conn, record.id)
    assert run is not None
    return run


@pytest.mark.parametrize("entry", _DOABLE_EXCLUSION_TAGS)
def test_each_shared_exclusion_tag_on_a_parent_pauses_its_run(
    store: Store, entry: str
) -> None:
    tag = entry + "example" if entry.endswith(":") else entry
    run = _run(store, _parent(store, tag))
    with store.pool.connection() as conn:
        assert paused_parents(conn, [run]) == {run.id}


@pytest.mark.parametrize("kind", ["todo", "memory"])
def test_parent_pauses_apply_to_records_of_any_kind(store: Store, kind: str) -> None:
    run = _run(store, _parent(store, "halt", kind=kind))
    with store.pool.connection() as conn:
        assert paused_parents(conn, [run]) == {run.id}


def test_tags_outside_the_shared_list_and_other_namespaces_do_not_pause(
    store: Store,
) -> None:
    parent = _parent(store, "pause-example")
    _tag(store, parent, "halt", "LABEL")
    run = _run(store, parent)
    with store.pool.connection() as conn:
        assert paused_parents(conn, [run]) == set()


@pytest.mark.parametrize("hours", [1, -1, None])
def test_only_a_live_claimed_by_lease_on_the_parent_pauses_a_run(
    store: Store, hours: int | None
) -> None:
    parent = _parent(store, "claimed-by:example")
    expires = datetime.now(UTC) + timedelta(hours=hours) if hours is not None else None
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE ref_tags rt SET expires_at = %s FROM tags t "
            "WHERE rt.tag_id = t.tag_id AND rt.ref_id = %s "
            "AND t.namespace = 'OPEN' AND t.value = %s",
            (expires, parent, "claimed-by:example"),
        )
    run = _run(store, parent)
    with store.pool.connection() as conn:
        assert paused_parents(conn, [run]) == ({run.id} if hours == 1 else set())


@pytest.mark.parametrize("status", sorted(TERMINAL_TODO_STATUSES))
def test_each_finished_parent_status_lifts_all_its_pause_tags(
    store: Store, status: str
) -> None:
    tags = [
        entry + "example" if entry.endswith(":") else entry
        for entry in _DOABLE_EXCLUSION_TAGS
    ]
    parent = _parent(store, *tags)
    _tag(store, parent, status, "STATUS")
    store.add_tag(
        parent,
        Tag.open("claimed-by:example"),
        set_by="agent",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    run = _run(store, parent)
    with store.pool.connection() as conn:
        assert paused_parents(conn, [run]) == set()


def test_a_retired_parent_gates_nothing(store: Store) -> None:
    parent = _parent(store, "halt")
    run = _run(store, parent)
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET retired_at = now() WHERE ref_id = %s", (parent,))
        assert paused_parents(conn, [run]) == set()


def test_the_served_wait_exempts_only_the_run_that_names_it(store: Store) -> None:
    wait = "waiting-for:example"
    parent = _parent(store, wait)
    serving = _run(store, parent, serves=wait)
    sibling = _run(store, parent)
    with store.pool.connection() as conn:
        assert paused_parents(conn, [serving, sibling]) == {sibling.id}


@pytest.mark.parametrize("other", ["ask-user", "waiting-for:other"])
def test_another_parent_tag_still_pauses_a_run_that_serves_a_wait(
    store: Store, other: str
) -> None:
    wait = "waiting-for:example"
    run = _run(store, _parent(store, wait, other), serves=wait)
    with store.pool.connection() as conn:
        assert paused_parents(conn, [run]) == {run.id}


@pytest.mark.parametrize("tag", ["halt", "ask-user", "child-failed:example"])
def test_naming_a_tag_other_than_a_wait_exempts_nothing(store: Store, tag: str) -> None:
    run = _run(store, _parent(store, tag), serves=tag)
    with store.pool.connection() as conn:
        assert paused_parents(conn, [run]) == {run.id}


def test_a_run_without_a_parent_is_never_parent_paused(store: Store) -> None:
    run = _run(store)
    _tag(store, run.id, "halt")
    conn = Mock()
    assert paused_parents(conn, [run]) == set()
    conn.execute.assert_not_called()


@pytest.mark.parametrize("status", [None, *sorted(TERMINAL_TODO_STATUSES)])
def test_own_record_tags_pause_even_a_finished_record_that_serves_the_wait(
    store: Store, status: str | None
) -> None:
    wait = "waiting-for:example"
    run = _run(store, serves=wait)
    _tag(store, run.id, wait)
    if status is not None:
        _tag(store, run.id, status, "STATUS")
    with store.pool.connection() as conn:
        assert paused_records(conn, [run]) == {run.id}


def test_parent_tags_do_not_pause_the_runs_own_record(store: Store) -> None:
    run = _run(store, _parent(store, "halt"))
    with store.pool.connection() as conn:
        assert paused_records(conn, [run]) == set()


def test_a_retired_record_has_no_pause_rows(store: Store) -> None:
    run = _run(store)
    _tag(store, run.id, "halt")
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET retired_at = now() WHERE ref_id = %s", (run.id,))
        assert paused_records(conn, [run]) == set()


@pytest.mark.parametrize("own,parent", [(True, False), (False, True), (True, True)])
def test_pause_decisions_agree_with_the_jobs_todays_claim_refuses(
    store: Store, own: bool, parent: bool
) -> None:
    blocked = _run(store, _parent(store, "halt"))
    finished = _parent(store, "halt")
    _tag(store, finished, "done", "STATUS")
    finished_run = _run(store, finished)
    wait = "waiting-for:example"
    serving = _run(store, _parent(store, wait), serves=wait)
    own_tag = _run(store)
    _tag(store, own_tag.id, "halt")
    clear = _run(store)
    runs = [blocked, finished_run, serving, own_tag, clear]
    expected = ({own_tag.id} if own else set()) | ({blocked.id} if parent else set())
    with store.pool.connection() as conn:
        paused = (paused_records(conn, runs) if own else set()) | (
            paused_parents(conn, runs) if parent else set()
        )
        assert paused == expected
        claimed = claim_executor_jobs(
            conn,
            executor="claude_docker",
            limit=len(runs),
            exclude_paused=own,
            parent_not_paused=parent,
            reserve_host_id="maple",
        )
        assert {run.id for run in runs} - {row[0] for row in claimed} == paused


class _CountingConnection:
    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.statements = 0

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self.statements += 1
        return self.connection.execute(*args, **kwargs)


@pytest.mark.parametrize("decision", [paused_records, paused_parents])
def test_many_runs_use_one_statement_and_return_run_ids(
    store: Store, decision: Callable[..., set[int]]
) -> None:
    parent = _parent(store, "halt")
    runs = [_run(store, parent) for _ in range(20)]
    for run in runs:
        _tag(store, run.id, "halt")
    with store.pool.connection() as conn:
        counted = _CountingConnection(conn)
        assert decision(counted, runs) == {run.id for run in runs}
        assert counted.statements == 1
        # Future attempts can have ids distinct from their records.
        attempts = [replace(run, id=run.id + 1_000_000) for run in runs]
        assert decision(counted, attempts) == {run.id for run in attempts}
        assert counted.statements == 2


@pytest.mark.parametrize("decision", [paused_records, paused_parents])
def test_an_empty_run_list_executes_no_statement(
    decision: Callable[..., set[int]],
) -> None:
    conn = Mock()
    assert decision(conn, []) == set()
    conn.execute.assert_not_called()


def test_runs_without_records_execute_no_record_pause_statement(store: Store) -> None:
    run = replace(_run(store), record=None)
    conn = Mock()
    assert paused_records(conn, [run]) == set()
    conn.execute.assert_not_called()


def test_the_read_returns_each_pause_tag_with_the_terminal_flag(store: Store) -> None:
    parent = _parent(store, "halt", "waiting-for:example", "pause-example")
    _tag(store, parent, "done", "STATUS")
    live = _parent(store, "ask-user")
    retired = _parent(store, "halt")
    with store.pool.connection() as conn:
        conn.execute("UPDATE refs SET retired_at = now() WHERE ref_id = %s", (retired,))
        rows = pause_tags(
            conn,
            ids=[parent, live, retired],
            doable_exclusion_sql=_doable_exclusion_clause("t", "rt"),
            terminal_todo_statuses=sorted(TERMINAL_TODO_STATUSES),
        )
        assert set(rows) == {
            (parent, "halt", True),
            (parent, "waiting-for:example", True),
            (live, "ask-user", False),
        }
