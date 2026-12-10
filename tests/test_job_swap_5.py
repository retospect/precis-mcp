"""Handler writes use runs and their things when the run switch is selected."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record
from mcp_dispatch_pg.registry import type_put

import precis.content as api
from precis import jobapi, jobrun
from precis.content import bind, gate, registry
from precis.content.document import DocumentHandler
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.todo import TodoHandler
from precis.dispatch import Hub
from precis.errors import BadInput, Denied, NotFound
from precis.handlers.job import JobHandler
from precis.store.revision_context import revision_context
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.utils import surface_scope
from precis.workers import job_types
from precis.workers.executors import claude_docker, coordinator, devin_api, ssh_node
from precis.workers.job_types import JobTypeSpec

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
pytestmark = [pytest.mark.db, pytest.mark.usefixtures("job_run_enabled")]

HOLDER = jobrun.Holder("test-worker", "worker", "first")
LEASE = timedelta(minutes=5)
WORK = "handler-work"


@pytest.fixture(autouse=True)
def request_identity() -> Iterator[None]:
    with revision_context(actor=ACTOR):
        yield


@pytest.fixture
def jobs(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> JobHandler:
    spec = JobTypeSpec(
        name=WORK,
        params_schema={"type": "object"},
        compatible_executors=frozenset({"ssh_node"}),
        requires=frozenset(),
        description="Handler work",
        dispatch=lambda *args: None,
    )
    monkeypatch.setitem(job_types._REGISTRY, WORK, spec)
    return JobHandler(hub=hub)


@pytest.fixture
def parent(job_store_connection: psycopg.Connection[Any]) -> int:
    conn = job_store_connection
    if "todo" not in registry_rows(conn):
        register_type(conn, type="todo", code="td")
    record = bind(conn, actor=ACTOR).put(
        "todo", title="Parent", data={"executor": "ssh_node", "keep": "value"}
    )
    conn.commit()
    return record.id


def _put(jobs: JobHandler, parent: int, **kwargs: Any) -> int:
    response = jobs.put(job_type=WORK, parent_id=parent, **kwargs)
    assert response.ref_id is not None
    return response.ref_id


def _run(conn: psycopg.Connection[Any], number: int) -> jobrun.Run:
    run = jobrun.get(conn, number)
    assert run is not None
    return run


def _thing(conn: psycopg.Connection[Any], number: int) -> Record:
    record = _run(conn, number).record
    assert record is not None
    return bind(conn, actor=ACTOR).get(record)[0]


def test_put_carries_request_identity_marks_tags_and_links(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    target = bind(conn, actor=ACTOR).put("memory", title="Subject", text="Subject body")
    conn.commit()
    response = jobs.put(
        job_type=WORK,
        parent_id=parent,
        text="Requested work",
        params={"target_node": "test-source", "resources": {"wall_seconds": 100}},
        requires={"cpu": 1},
        prio=3,
        tags=["project:example"],
        link=f"memory:{target.id}",
        rel="related-to",
        idem_key="one-request",
    )
    assert response.ref_id is not None and not response.reused
    run = _run(conn, response.ref_id)
    assert run.record is not None and run.parent == parent
    assert run.created_by == ACTOR and run.created_by != jobapi.WORKER_ACTOR
    assert run.origin == "agent" and run.prio == 3
    assert run.target_host == "test-source" and run.requires == {"cpu": 1}
    assert run.share_key == WORK and run.idem_key == "one-request"
    content = bind(conn, actor=ACTOR)
    thing = content.get(run.record)[0]
    assert thing.created_by == ACTOR and thing.text == "Requested work"
    assert thing.tags == ["project:example"]
    assert "STATUS:queued" not in thing.tags
    assert any(edge.dst == target.id for edge in content.links(run.record))
    assert f"created job id={run.id} (STATUS:queued" in response.body


def test_put_idem_returns_live_run_without_changing_its_thing(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    first = _put(jobs, parent, idem_key="same", tags=["first"])
    again = jobs.put(job_type=WORK, parent_id=parent, idem_key="same", tags=["second"])
    assert again.ref_id == first and again.reused
    assert again.body == (
        f"existing job id={first} for idem_key='same' is still active "
        "(returning that id instead of creating a duplicate)"
    )
    assert len(jobrun.runs(conn, jobrun.Where(idem_key="same"))) == 1
    assert _thing(conn, first).tags == ["first"]
    jobs.tag(id=first, add=["STATUS:cancelled"])
    fresh = _put(jobs, parent, idem_key="same")
    assert fresh != first


def test_put_refuses_caller_status_without_minting(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    with pytest.raises(BadInput, match="STATUS:"):
        _put(jobs, parent, tags=["STATUS:failed"], idem_key="bad-status")
    assert jobrun.runs(job_store_connection, jobrun.Where(idem_key="bad-status")) == []


def test_put_preserves_derived_origin_and_coordinator_inheritance(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    with revision_context(actor=ACTOR, trust_actor_type="human"):
        number = _put(jobs, parent)
    assert _run(conn, number).origin == "human"
    coordinator_id, _ = jobrun.put(
        conn,
        WORK,
        "coordinator",
        ACTOR,
        thing=True,
        title="Coordinator",
        origin="recurring",
        parent=parent,
    )
    conn.commit()
    child = _put(jobs, coordinator_id)
    assert _run(conn, child).origin == "recurring"
    with pytest.raises(BadInput, match="conflicts with the parent"):
        _put(jobs, coordinator_id, origin="agent")


def test_plain_tags_add_remove_and_missing_removal_receipt(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    assert (
        jobs.tag(id=number, add=["project:example"]).body == f"tagged job id={number}"
    )
    record = _run(conn, number).record
    assert record is not None
    assert bind(conn, actor=ACTOR).get(record)[0].tags == ["project:example"]
    assert (
        jobs.tag(id=number, remove=["project:example"]).body
        == f"untagged job id={number}"
    )
    assert bind(conn, actor=ACTOR).get(record)[0].tags == []
    assert jobs.tag(id=number, remove=["absent"]).body == (
        f"no change to job id={number} (no such tag, unchanged: absent)"
    )


@pytest.mark.parametrize("operation", ["add", "remove"])
def test_plain_tags_refuse_a_run_without_a_thing(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    operation: str,
) -> None:
    conn = job_store_connection
    number, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    conn.commit()
    with pytest.raises(BadInput, match=f"job id={number} has no thing") as error:
        if operation == "add":
            jobs.tag(id=number, add=["project:example"])
        else:
            jobs.tag(id=number, remove=["project:example"])
    assert "tag its parent record instead" in str(error.value)
    assert _run(conn, number).state == "queued"


def test_status_removal_is_refused_before_any_other_write(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    number = _put(jobs, parent)
    with pytest.raises(BadInput, match="removing STATUS:"):
        jobs.tag(id=number, remove=["STATUS:queued"], add=["project:example"], prio=1)
    run = _run(job_store_connection, number)
    assert run.prio == 5 and run.state == "queued"
    assert _thing(job_store_connection, number).tags == []


def test_status_guard_cancellation_and_same_status_do_not_write_a_status_tag(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    jobs.tag(id=number, add=["STATUS:queued"])
    with pytest.raises(BadInput, match="cannot set STATUS:running"):
        jobs.tag(id=number, add=["STATUS:running"])
    jobs.tag(id=number, add=["STATUS:cancel_requested"])
    run = _run(conn, number)
    assert run.state == "cancelled"
    assert _thing(conn, number).tags == []
    [event] = jobrun.history(conn, [number], names=["cancelled"])
    assert event.actor == ACTOR and event.payload == {"by": "agent tag"}


def test_tag_add_then_remove_keeps_the_existing_order_and_receipt(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    response = jobs.tag(id=number, add=["project:example"], remove=["project:example"])
    assert response.body == f"tagged/untagged job id={number}"
    assert _thing(conn, number).tags == []


def test_status_failed_bubbles_on_the_parent_through_content(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    jobs.tag(id=number, add=["STATUS:failed"])
    assert _run(conn, number).state == "failed"
    assert "child-failed" in bind(conn, actor=ACTOR).get(parent)[0].tags


def test_tag_batch_rolls_back_if_one_run_has_no_thing(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    first = _put(jobs, parent)
    second, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    conn.commit()
    with pytest.raises(BadInput, match="has no thing"):
        # The batch form takes a list of ids where the signature names one.
        jobs.tag(id=[first, second], add=["project:example"])  # type: ignore[arg-type]
    assert _thing(conn, first).tags == []


def test_retarget_changes_only_the_host_pin_and_audits_request_actor(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent, params={"target_node": "test-source", "keep": 7})
    monkeypatch.setattr("precis.workers.sweeper.retired_lane_nodes", lambda *a: {})
    response = jobs.put(
        id=number,
        mode="retarget",
        params={"target_node": "test-target"},
        text="spare capacity",
    )
    run = _run(conn, number)
    assert run.target_host == "test-target"
    assert run.params == {"target_node": "test-source", "keep": 7}
    assert "test-source -> test-target" in response.body
    [event] = jobrun.history(conn, [number], names=["retargeted"])
    assert event.actor == ACTOR and event.payload["reason"] == "spare capacity"


@pytest.mark.parametrize("refusal", ["state", "lane", "capability", "changed-pin"])
def test_retarget_keeps_existing_checks(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    conn = job_store_connection
    number = _put(
        jobs, parent, params={"target_node": "test-source"}, requires={"cpu": 1}
    )
    monkeypatch.setattr("precis.workers.sweeper.retired_lane_nodes", lambda *a: {})
    monkeypatch.setattr(
        jobs.store,
        "all_resource_slots",
        lambda: [SimpleNamespace(host="test-target", resource="cpu", capacity=1)],
    )
    if refusal == "state":
        assert jobrun.close(conn, number, "failed")
    elif refusal == "lane":
        monkeypatch.setattr(
            "precis.workers.sweeper.retired_lane_nodes",
            lambda *a: {"test-target": "retired"},
        )
    elif refusal == "capability":
        monkeypatch.setattr(jobs.store, "all_resource_slots", lambda: [])
    else:
        monkeypatch.setattr(jobrun, "pin", lambda *a, **k: False)
    conn.commit()
    with pytest.raises(BadInput):
        jobs.put(
            id=number,
            mode="retarget",
            params={"target_node": "test-target"},
            text="move work",
        )
    assert _run(conn, number).target_host == "test-source"


def _wait(conn: psycopg.Connection[Any], number: int, *, paused: bool = False) -> None:
    assert jobrun.take(conn, number, HOLDER, LEASE) is not None
    at = datetime.now(UTC) + timedelta(hours=1)
    wake = {
        "kind": "at_time",
        "payload": {
            "ts": at.timestamp(),
            "why": "quota pause" if paused else "retry later",
        },
    }
    assert jobrun.wait(conn, number, HOLDER, "waiting_time", wake, at)
    conn.commit()


def test_wake_requeues_a_waiting_run_and_keeps_quota_protection(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    _wait(conn, number, paused=True)
    with pytest.raises(BadInput, match="protected quota/pause"):
        jobs.put(id=number, mode="wake", reason="ready")
    assert _run(conn, number).state == "waiting_time"
    response = jobs.put(id=number, mode="wake", force=True, reason="ready")
    assert "STATUS:waiting_time → STATUS:queued" in response.body
    run = _run(conn, number)
    assert run.state == "queued" and run.claimed_by is None
    [event] = jobrun.history(conn, [number], names=["woken"])
    assert event.actor == ACTOR
    with pytest.raises(BadInput, match="only STATUS:waiting_time"):
        jobs.put(id=number, mode="wake")


def test_waiting_cancellation_receipt_names_the_actual_terminal_state(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    _wait(conn, number)
    response = jobs.tag(id=number, add=["STATUS:cancel_requested"])
    assert "STATUS:waiting_time -> STATUS:cancelled" in response.body
    assert _run(conn, number).state == "cancelled"


def test_extend_sums_scratch_data_moves_deadline_and_sizes_every_budget_reader(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent, params={"resources": {"wall_seconds": 30000}})
    deadline = datetime.now(UTC) + timedelta(hours=1)
    assert jobrun.deadline(conn, number, deadline)
    conn.commit()
    for seconds in (600, 900):
        response = jobs.put(
            id=number, mode="extend", seconds=seconds, reason="more work"
        )
        assert "extended 1 job" in response.body
    run = _run(conn, number)
    assert run.deadline == deadline + timedelta(seconds=1500)
    assert run.params == {"resources": {"wall_seconds": 30000}}
    assert run.data["extended_s"] == 1500
    meta = jobapi.run_meta(run)
    assert ssh_node._wall_bound_seconds(meta) == 31500 + ssh_node._LEASE_MARGIN_S
    assert claude_docker._lease_seconds(meta) == 31500 + claude_docker._LEASE_MARGIN_S
    assert devin_api._wall_seconds(meta) == 31500
    assert coordinator._children_wake_deadline_s(conn, [number]) == max(
        31500 + coordinator._WAKE_DEADLINE_MARGIN_S,
        coordinator._wake_deadline_hours_default() * 3600,
    )
    events = jobrun.history(conn, [number], names=["extended"])
    assert [event.payload["wall_seconds"] for event in events] == [
        {"old": 30000, "new": 30600},
        {"old": 30600, "new": 31500},
    ]
    assert all(event.actor == ACTOR for event in events)


def test_extend_deadline_only_and_refuse_terminal_or_empty_budget(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    with pytest.raises(BadInput, match="nothing to extend"):
        jobs.put(id=number, mode="extend", seconds=30, reason="more work")
    deadline = datetime.now(UTC) + timedelta(hours=1)
    assert jobrun.deadline(conn, number, deadline)
    conn.commit()
    jobs.put(id=number, mode="extend", seconds=30, reason="more work")
    run = _run(conn, number)
    assert run.deadline == deadline + timedelta(seconds=30)
    assert run.data["extended_s"] == 30 and run.params == {}
    jobs.tag(id=number, add=["STATUS:cancelled"])
    with pytest.raises(BadInput, match="completed job"):
        jobs.put(id=number, mode="extend", seconds=30, reason="more work")


def test_extend_group_resolves_record_children_and_links(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    child = content.put("todo", title="Child", parent=parent)
    other = content.put("todo", title="Other")
    conn.commit()
    direct = _put(jobs, parent, params={"resources": {"wall_seconds": 100}})
    descendant = _put(jobs, child.id, params={"resources": {"wall_seconds": 100}})
    linked = _put(
        jobs,
        other.id,
        params={"resources": {"wall_seconds": 100}},
        link=f"todo:{parent}",
    )
    terminal = _put(jobs, parent, params={"resources": {"wall_seconds": 100}})
    jobs.tag(id=terminal, add=["STATUS:cancelled"])
    response = jobs.put(
        mode="extend", under=f"todo:{parent}", seconds=30, reason="group needs time"
    )
    assert (
        "extended 3 job(s)" in response.body and "skipped terminal: 1" in response.body
    )
    assert all(
        _run(conn, n).data["extended_s"] == 30 for n in (direct, descendant, linked)
    )
    assert not (_run(conn, terminal).data or {}).get("extended_s")


@pytest.mark.parametrize(
    "cap", ["_UNDER_MEMBER_CAP", "_UNDER_JOB_CAP", "_EXTEND_GROUP_CAP"]
)
def test_extend_group_refuses_incomplete_or_oversized_sets_before_writing(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    cap: str,
) -> None:
    conn = job_store_connection
    bind(conn, actor=ACTOR).put("todo", title="Child", parent=parent)
    conn.commit()
    numbers = [
        _put(jobs, parent, params={"resources": {"wall_seconds": 100}})
        for _ in range(2)
    ]
    monkeypatch.setattr("precis.handlers.job." + cap, 1)
    with pytest.raises(BadInput):
        jobs.put(mode="extend", under=parent, seconds=30, reason="more work")
    assert all(
        not (_run(conn, number).data or {}).get("extended_s") for number in numbers
    )


@pytest.mark.parametrize("latch", ["plain", "numbered", "both"])
def test_retry_edits_parent_with_content_and_clears_failure_tags(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
    latch: str,
) -> None:
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    content.edit(
        parent, data={"llm_tier": "opus", "unpark_attempts": 4, "last_parked_at": "old"}
    )
    conn.commit()
    number = _put(jobs, parent)
    assert jobrun.close(conn, number, "failed")
    bubbles = {
        "plain": ["child-failed"],
        "numbered": [f"child-failed:{number}"],
        "both": ["child-failed", f"child-failed:{number}"],
    }
    content.tag(parent, add=[*bubbles[latch], "child-failed-final", "keep"])
    conn.commit()
    original = Content.edit

    def tracked_edit(self: Content, *args: Any, **kwargs: Any) -> Any:
        edit(*args, **kwargs)
        return original(self, *args, **kwargs)

    edit = Mock()
    monkeypatch.setattr(Content, "edit", tracked_edit)
    response = jobs.put(id=number, mode="retry", model="sonnet")
    assert (
        "retry queued" in response.body and "reset the unpark budget" in response.body
    )
    record = content.get(parent)[0]
    assert record.data == {
        "executor": "ssh_node",
        "keep": "value",
        "llm_tier": "sonnet",
    }
    assert record.tags == ["keep"]
    edit.assert_called_once_with(
        parent,
        data={"llm_tier": "sonnet", "unpark_attempts": None, "last_parked_at": None},
    )
    assert _run(conn, number).state == "failed"


@pytest.mark.parametrize("prior", [None, "invalid", 0, 1000000000])
def test_retry_cancel_floor_advances_without_regressing(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    prior: Any,
) -> None:
    from precis.workers.job_types.plan_dispatch import (
        _CANCEL_FLOOR_KEY,
        _REQUEUE_ON_CANCEL,
    )

    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    content.edit(parent, data={_CANCEL_FLOOR_KEY: prior})
    content.tag(parent, add=[f"plan:{parent}"])
    number, _ = jobrun.put(
        conn, sorted(_REQUEUE_ON_CANCEL)[0], "ssh_node", ACTOR, parent=parent
    )
    assert jobrun.close(conn, number, "cancelled")
    content.tag(parent, add=[f"child-failed:{number}"])
    conn.commit()
    response = jobs.put(id=number, mode="retry")
    assert "retry queued" in response.body
    data = content.get(parent)[0].data
    assert isinstance(data, dict)
    assert data[_CANCEL_FLOOR_KEY] == (
        max(prior, number) if isinstance(prior, int) else number
    )
    assert f"child-failed:{number}" not in content.get(parent)[0].tags


def test_missing_run_refuses_write(jobs: JobHandler) -> None:
    with pytest.raises(NotFound, match="job id="):
        jobs.tag(id=999999999, add=["project:example"])


# ── the content gate on the run modes (gr8888537) ───────────────────────────

WALL = {"resources": {"wall_seconds": 100}}


def test_a_read_only_run_refuses_every_run_mode_before_writing(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """wake, retarget, extend (one job, a group, and a root with no live
    job under it) and retry are refused at the door in a read-only process,
    and nothing they would write changes."""
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    waiting = _put(jobs, parent)
    _wait(conn, waiting)
    queued = _put(jobs, parent, params={"target_node": "test-source"})
    live = _put(jobs, parent, params=WALL)
    assert jobrun.deadline(conn, live, datetime.now(UTC) + timedelta(hours=1))
    failed = _put(jobs, parent)
    assert jobrun.close(conn, failed, "failed")
    content.tag(parent, add=[f"child-failed:{failed}"])
    empty = content.put("todo", title="Nothing under it")
    conn.commit()
    monkeypatch.setattr("precis.workers.sweeper.retired_lane_nodes", lambda *a: {})
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    calls: list[dict[str, Any]] = [
        {"id": waiting, "mode": "wake", "reason": "ready"},
        {
            "id": queued,
            "mode": "retarget",
            "params": {"target_node": "test-target"},
            "text": "move work",
        },
        {"id": live, "mode": "extend", "seconds": 30, "reason": "more work"},
        {"under": f"todo:{parent}", "mode": "extend", "seconds": 30, "reason": "x"},
        {"under": f"todo:{empty.id}", "mode": "extend", "seconds": 30, "reason": "x"},
        {"id": failed, "mode": "retry"},
    ]
    for call in calls:
        with pytest.raises(Denied):
            jobs.put(**call)
    assert _run(conn, waiting).state == "waiting_time"
    assert _run(conn, queued).target_host == "test-source"
    assert not (_run(conn, live).data or {}).get("extended_s")
    assert f"child-failed:{failed}" in content.get(parent)[0].tags
    assert not jobrun.history(
        conn, [waiting, queued, live], names=["woken", "retargeted", "extended"]
    )


def test_extend_under_judges_its_root_and_the_records_it_walks(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An under= root the caller may not read answers as missing; a record
    walked under a readable root that the caller may not read is left out
    with the jobs that hang on it."""
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    other = content.put("todo", title="Other")
    theirs = content.put("memory", title="Theirs", text="t", owner="someone-else")
    # A memory stands alone (no parent), so the record walked under the
    # root is a todo, owned elsewhere and made owner-private for the test.
    hidden = content.put("todo", title="Hidden", owner="someone-else", parent=parent)
    conn.commit()
    seen = _put(jobs, parent, params=WALL)
    behind = _put(jobs, other.id, params=WALL, link=f"todo:{hidden.id}")
    on_theirs = _put(jobs, other.id, params=WALL, link=f"memory:{theirs.id}")
    monkeypatch.setattr(MemoryHandler, "owner_private", True)
    monkeypatch.setattr(TodoHandler, "owner_private", True)
    with pytest.raises(NotFound):
        jobs.put(
            mode="extend", under=f"memory:{theirs.id}", seconds=30, reason="theirs"
        )
    response = jobs.put(
        mode="extend", under=f"todo:{parent}", seconds=30, reason="group"
    )
    assert "extended 1 job(s)" in response.body, response.body
    assert _run(conn, seen).data["extended_s"] == 30
    for number in (behind, on_theirs):
        assert not (_run(conn, number).data or {}).get("extended_s")


def _record(conn: psycopg.Connection[Any], number: int) -> int:
    record = _run(conn, number).record
    assert record is not None
    return record


def _refusing(*ids: int) -> Any:
    """A request credential that admits every record but ``ids``."""
    return gate.credential(lambda kind, id: id not in ids)


def test_a_credential_is_judged_on_every_id_a_run_mode_writes(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A credential that admits some of the records a call names or reaches
    passes none on the strength of another: wake, retarget, extend (by id
    and under= a root), retry (the job and its parent) and tag (one id and
    a batch) are refused on the one id the credential does not admit, and
    nothing changes."""
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    waiting = _put(jobs, parent)
    _wait(conn, waiting)
    queued = _put(jobs, parent, params={"target_node": "test-source"})
    live = _put(jobs, parent, params=WALL)
    assert jobrun.deadline(conn, live, datetime.now(UTC) + timedelta(hours=1))
    failed = _put(jobs, parent)
    assert jobrun.close(conn, failed, "failed")
    content.tag(parent, add=[f"child-failed:{failed}"])
    conn.commit()
    monkeypatch.setattr("precis.workers.sweeper.retired_lane_nodes", lambda *a: {})
    extend = {"mode": "extend", "seconds": 30, "reason": "more work"}
    cases: list[tuple[int, dict[str, Any]]] = [
        (_record(conn, waiting), {"id": waiting, "mode": "wake", "reason": "ready"}),
        (
            _record(conn, queued),
            {
                "id": queued,
                "mode": "retarget",
                "params": {"target_node": "test-target"},
                "text": "move work",
            },
        ),
        (_record(conn, live), {"id": live, **extend}),
        (parent, {"under": f"todo:{parent}", **extend}),
        (_record(conn, failed), {"id": failed, "mode": "retry"}),
        (parent, {"id": failed, "mode": "retry"}),
    ]
    for hidden, call in cases:
        with _refusing(hidden), pytest.raises(NotFound):
            jobs.put(**call)
    with _refusing(_record(conn, queued)), pytest.raises(NotFound):
        jobs.tag(id=queued, add=["project:one"])
    # The batch form takes a list of ids where the signature names one.
    batch: Any = [waiting, queued]
    with _refusing(_record(conn, queued)), pytest.raises(NotFound):
        jobs.tag(id=batch, add=["project:batch"])
    assert _run(conn, waiting).state == "waiting_time"
    assert _run(conn, queued).target_host == "test-source"
    assert not (_run(conn, live).data or {}).get("extended_s")
    assert f"child-failed:{failed}" in content.get(parent)[0].tags
    for number in (waiting, queued):
        tags = _thing(conn, number).tags
        assert "project:one" not in tags and "project:batch" not in tags
    assert not jobrun.history(
        conn, [waiting, queued, live], names=["woken", "retargeted", "extended"]
    )


def test_extend_under_limits_the_group_to_the_jobs_the_credential_admits(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """A group under a root the credential admits extends only the jobs
    whose own record it admits, and names no other; when it admits none,
    the target list is empty and nothing is written or named."""
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    other = content.put("todo", title="Other")
    lone = content.put("todo", title="Lone")
    conn.commit()
    shown = _put(jobs, parent, params=WALL)
    kept_out = _put(jobs, parent, params=WALL)
    linked_out = _put(jobs, other.id, params=WALL, link=f"todo:{parent}")
    only = _put(jobs, lone.id, params=WALL)
    with _refusing(_record(conn, kept_out), _record(conn, linked_out)):
        response = jobs.put(
            mode="extend", under=f"todo:{parent}", seconds=30, reason="group"
        )
    assert "extended 1 job(s)" in response.body, response.body
    assert f"jo{kept_out}" not in response.body
    assert f"jo{linked_out}" not in response.body
    assert _run(conn, shown).data["extended_s"] == 30
    for number in (kept_out, linked_out):
        assert not (_run(conn, number).data or {}).get("extended_s")
    with _refusing(_record(conn, only)):
        response = jobs.put(
            mode="extend", under=f"todo:{lone.id}", seconds=30, reason="lone"
        )
    assert "extended 0 job(s)" in response.body and f"jo{only}" not in response.body
    assert not (_run(conn, only).data or {}).get("extended_s")


def test_a_surface_without_the_job_kind_refuses_retry_and_submit(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The surface rule binds even where no job record is judged: a new
    job, and a retry, which writes the parent todo."""
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    failed = _put(jobs, parent)
    assert jobrun.close(conn, failed, "failed")
    content.tag(parent, add=[f"child-failed:{failed}"])
    conn.commit()
    monkeypatch.setattr(
        surface_scope, "surface_disabled_kinds", lambda: frozenset({"job"})
    )
    with pytest.raises(NotFound):
        jobs.put(id=failed, mode="retry")
    with pytest.raises(NotFound):
        jobs.put(job_type=WORK, parent_id=parent)
    assert f"child-failed:{failed}" in content.get(parent)[0].tags
    runs = jobapi.runs(conn, jobapi.Where(job_type=WORK), limit=50)
    assert [run.id for run in runs] == [failed]


# ── review round 3: affirmative decisions, refusals that disclose nothing ───

TOKEN = "ghp_" + "A" * 36
MISSING = 999999999


def _said(error: pytest.ExceptionInfo[Exception], number: int) -> str:
    return str(error.value).replace(str(number), "N")


def test_a_run_without_a_record_needs_an_unscoped_caller(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """A recordless run gives a credential nothing to judge: under any
    credential it answers as missing to every run mode and is left out of
    an under= group; an unscoped caller still reaches it."""
    conn = job_store_connection
    shown = _put(jobs, parent, params=WALL)
    bare, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent, params=WALL)
    waiting, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    conn.commit()
    _wait(conn, waiting)
    calls: list[dict[str, Any]] = [
        {"id": bare, "mode": "extend", "seconds": 30, "reason": "x"},
        {"id": waiting, "mode": "wake", "reason": "ready"},
        {
            "id": bare,
            "mode": "retarget",
            "params": {"target_node": "test-target"},
            "text": "move",
        },
        {"id": bare, "mode": "retry"},
    ]
    with _refusing():
        for call in calls:
            with pytest.raises(NotFound, match=r"job id=\d+ not found"):
                jobs.put(**call)
        with pytest.raises(NotFound, match=f"job id={bare} not found"):
            jobs.tag(id=bare, add=["STATUS:cancel_requested"])
        response = jobs.put(
            mode="extend", under=f"todo:{parent}", seconds=30, reason="group"
        )
    assert "extended 1 job(s)" in response.body, response.body
    assert f"jo{bare}" not in response.body
    assert _run(conn, shown).data["extended_s"] == 30
    assert not (_run(conn, bare).data or {}).get("extended_s")
    assert _run(conn, bare).state == "queued"
    assert _run(conn, waiting).state == "waiting_time"
    response = jobs.put(mode="extend", under=f"todo:{parent}", seconds=30, reason="all")
    assert "extended 2 job(s)" in response.body, response.body
    jobs.tag(id=bare, add=["STATUS:cancel_requested"])
    assert _run(conn, bare).state == "cancelled"


def test_a_refused_run_answers_exactly_as_a_missing_one(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """A run the credential does not admit says nothing about itself: not
    its status (a terminal extend, a refused transition, a wake or retry
    in the wrong state) and not its backing record's handle."""
    conn = job_store_connection
    failed = _put(jobs, parent, params=WALL)
    assert jobrun.close(conn, failed, "failed")
    queued = _put(jobs, parent)
    conn.commit()
    calls: list[tuple[str, dict[str, Any]]] = [
        ("put", {"mode": "extend", "seconds": 30, "reason": "x"}),
        ("put", {"mode": "wake", "reason": "ready"}),
        ("put", {"mode": "retry"}),
        ("tag", {"add": ["STATUS:running"]}),
    ]
    for number in (failed, queued):
        record = _record(conn, number)
        for verb, args in calls:
            with pytest.raises(NotFound) as missing:
                getattr(jobs, verb)(id=MISSING, **args)
            with _refusing(record), pytest.raises(NotFound) as refused:
                getattr(jobs, verb)(id=number, **args)
            said = _said(refused, number)
            assert said == _said(missing, MISSING), (verb, args, said)
            assert "STATUS" not in said and str(record) not in said
    assert _run(conn, failed).state == "failed"
    assert _run(conn, queued).state == "queued"


def test_an_idem_hit_names_the_existing_run_only_to_a_caller_who_may_see_it(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """The existing run's number is returned only when the caller may see
    it; and a key carrying a credential is refused, since two such keys
    would mask to one stored key and dedupe onto each other."""
    conn = job_store_connection
    first = _put(jobs, parent, idem_key="shared-key")
    with _refusing(_record(conn, first)):
        with pytest.raises(BadInput, match="idem_key is in use") as hit:
            jobs.put(job_type=WORK, parent_id=parent, idem_key="shared-key")
    assert f"id={first}" not in str(hit.value) and f"jo{first}" not in str(hit.value)
    assert len(jobrun.runs(conn, jobrun.Where(idem_key="shared-key"))) == 1
    again = jobs.put(job_type=WORK, parent_id=parent, idem_key="shared-key")
    assert again.ref_id == first and again.reused
    before = jobrun.runs(conn, jobrun.Where(parent=parent))
    for key in (f"a-{TOKEN}", f"a-{TOKEN[:-1]}B"):
        with pytest.raises(BadInput, match="idem_key carries a credential") as error:
            jobs.put(job_type=WORK, parent_id=parent, idem_key=key)
        assert TOKEN not in str(error.value)
    assert jobrun.runs(conn, jobrun.Where(parent=parent)) == before


def test_a_requested_failure_judges_the_parent_it_bubbles_to(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """STATUS:failed bubbles to the parent under the worker actor, so the
    parent is judged under the caller first: a credential that admits the
    job but not its parent changes neither."""
    conn = job_store_connection
    number = _put(jobs, parent)
    with _refusing(parent), pytest.raises(NotFound):
        jobs.tag(id=number, add=["STATUS:failed"])
    assert _run(conn, number).state == "queued"
    assert not any(
        tag.startswith("child-failed")
        for tag in bind(conn, actor=ACTOR).get(parent)[0].tags
    )
    jobs.tag(id=number, add=["STATUS:failed"])
    assert _run(conn, number).state == "failed"
    assert "child-failed" in bind(conn, actor=ACTOR).get(parent)[0].tags


DOC, DOC_PARA = "jobdoctest", "jobdoctest_para"


def test_a_piece_named_as_parent_or_link_target_is_judged_by_its_root(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A piece (a paragraph of a document kind) has no kind of its own: the
    gate judges it by its root, read through the job door's Content (the
    write's own connection). Root admitted: the submit is written; root
    refused by the credential: the piece answers 'not found' as a parent
    and as a link target, and nothing is written."""
    conn = job_store_connection
    have = registry_rows(conn)
    for slug, code, parents in ((DOC, "zjd", []), (DOC_PARA, "zjp", [DOC])):
        if slug not in have:
            type_put(
                conn,
                slug=slug,
                code=code,
                module="content-test",
                history=True,
                parents=parents,
            )
    kind = cast(
        type[DocumentHandler],
        type(
            "JobDocTest",
            (DocumentHandler,),
            {
                "type": DOC,
                "code": "zjd",
                "piece_types": (DOC_PARA,),
                "spec": replace(MemoryHandler.spec, kind=DOC, title="Job doc test"),
            },
        ),
    )
    served = registry.handler_class
    monkeypatch.setattr(api, "core_kinds", lambda: frozenset({"todo", "memory", DOC}))
    monkeypatch.setattr(
        registry, "handler_class", lambda name: kind if name == DOC else served(name)
    )
    content = bind(conn, actor=ACTOR)
    thing = content.put(DOC, title="Doc", text="Abstract")
    piece = content.put(DOC_PARA, text="A paragraph", under=thing.id)
    conn.commit()
    assert DOC_PARA not in gate._declared() and DOC in gate._declared()
    shapes: list[dict[str, Any]] = [
        {"parent_id": piece.id},
        {"parent_id": parent, "link": piece.id},
    ]
    for args in shapes:
        with _refusing(thing.id), pytest.raises(NotFound, match="not found") as error:
            jobs.put(job_type=WORK, **args)
        assert piece.handle not in str(error.value)
    assert jobapi.runs(conn, jobapi.Where(job_type=WORK), limit=50) == []
    # Root admitted: the piece passes the gate. As a parent it then meets the
    # submit's own rule (a job parents on a todo or a build subject), which
    # names its type: the gate let it through. As a link target it is linked.
    with _refusing(), pytest.raises(BadInput, match="a job parents on a todo"):
        jobs.put(job_type=WORK, parent_id=piece.id)
    with _refusing():
        response = jobs.put(**{"job_type": WORK, **shapes[1]})
    assert response.ref_id is not None and not response.reused, response.body
    record = _record(conn, response.ref_id)
    assert any(edge.dst == piece.id for edge in content.links(record))
