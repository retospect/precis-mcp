"""Handler writes use runs and their things when the run switch is selected."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Content, Record

from precis import jobapi, jobrun
from precis.content import bind
from precis.dispatch import Hub
from precis.errors import BadInput, NotFound
from precis.handlers.job import JobHandler
from precis.store.revision_context import revision_context
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR, register_type, registry_rows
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
