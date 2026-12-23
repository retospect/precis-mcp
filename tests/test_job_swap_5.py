"""Handler writes use runs and their things when the run switch is selected."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import psycopg
import pytest
from mcp_dispatch_pg import Record
from mcp_dispatch_pg.registry import type_put

import precis.content as api
from precis import jobapi, jobrun
from precis.content import bind, gate, registry
from precis.content.document import DocumentHandler
from precis.content.kinds.memory import MemoryHandler
from precis.content.kinds.todo import TodoHandler
from precis.dispatch import Hub
from precis.errors import BadInput, Denied, NotFound, Unsupported
from precis.handlers.job import JobHandler
from precis.store.revision_context import revision_context
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.utils import surface_scope
from precis.workers import job_types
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


def test_an_active_idem_key_cannot_move_a_submit_to_another_parent(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    other = bind(conn, actor=ACTOR).put("todo", title="Separate tree")
    conn.commit()
    first = _put(jobs, parent, idem_key="one-tree")
    with pytest.raises(BadInput, match="idem_key is in use") as conflict:
        _put(jobs, other.id, idem_key="one-tree")
    assert f"id={first}" not in str(conflict.value)
    assert jobrun.runs(conn, jobrun.Where(parent=other.id)) == []
    assert _run(conn, first).parent == parent
    assert _put(jobs, parent, idem_key="one-tree") == first


def test_a_parent_cannot_retire_during_public_enqueue(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = bind(job_store_connection, actor=ACTOR)
    submit = jobrun.put
    observed = []

    def spy(*args: Any, **kw: Any) -> Any:
        # A separate transaction must skip this row until the insert commits.
        observed.append(peer.lock([parent]))
        job_store_connection.rollback()
        return submit(*args, **kw)

    monkeypatch.setattr(jobrun, "put", spy)
    number = _put(jobs, parent)
    assert observed == [[]]
    assert peer.lock([parent]) == [parent]
    assert _run(job_store_connection, number).parent == parent


def test_retirement_between_admission_and_lock_refuses_the_insert(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = bind(job_store_connection, actor=ACTOR)
    judge = jobs._gate

    def retire(*args: Any, **kw: Any) -> Any:
        granted = judge(*args, **kw)
        assert peer.lock([parent]) == [parent]
        peer.retire(parent)
        job_store_connection.commit()
        return granted

    monkeypatch.setattr(jobs, "_gate", retire)
    with pytest.raises(NotFound):
        _put(jobs, parent)
    assert jobrun.runs(job_store_connection, jobrun.Where(parent=parent)) == []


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
    first, _ = jobrun.put(
        conn,
        WORK,
        "coordinator",
        ACTOR,
        thing=True,
        title="Coordinator",
        origin="recurring",
        parent=parent,
    )
    coordinator_id = _thing(conn, first).id
    assert jobrun.close(conn, first, "failed", error="retry")
    second = jobrun.retry(conn, first, ACTOR)
    assert _thing(conn, second).id == coordinator_id
    conn.commit()
    from precis.slice_reader_scope import RUN_CREDENTIAL_KIND

    with gate.credential(lambda kind, id: kind != RUN_CREDENTIAL_KIND):
        with pytest.raises(NotFound, match="record .* not found"):
            _put(jobs, coordinator_id)
    with gate.credential(lambda kind, id: kind != RUN_CREDENTIAL_KIND or id == first):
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
        jobs.tag(id=number, remove=["STATUS:queued"], add=["project:example"])
    run = _run(job_store_connection, number)
    assert run.prio == 5 and run.state == "queued"
    assert _thing(job_store_connection, number).tags == []


def test_only_cancellation_changes_a_status_and_stays_on_the_run(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    for status in ("queued", "running", "failed"):
        with pytest.raises(Unsupported, match=status):
            jobs.tag(id=number, add=[f"STATUS:{status}"])
        assert _run(conn, number).state == "queued"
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


def test_waiting_cancellation_receipt_names_the_actual_terminal_state(
    jobs: JobHandler, parent: int, job_store_connection: psycopg.Connection[Any]
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    _wait(conn, number)
    response = jobs.tag(id=number, add=["STATUS:cancel_requested"])
    assert "STATUS:waiting_time -> STATUS:cancelled" in response.body
    assert _run(conn, number).state == "cancelled"


def test_missing_run_refuses_write(jobs: JobHandler) -> None:
    with pytest.raises(NotFound, match="job id="):
        jobs.tag(id=999999999, add=["project:example"])


# ── the content gate on the run modes (gr8888537) ───────────────────────────

WALL = {"resources": {"wall_seconds": 100}}


def test_read_only_refuses_writes_before_they_change_the_queue(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent, tags=["project:old"])
    before = _run(conn, number)
    tags = _thing(conn, number).tags
    history = jobapi.history(conn, [number])
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    with pytest.raises(Denied):
        jobs.put(job_type=WORK, parent_id=parent, idem_key="read-only")
    for args in (
        {"add": ["STATUS:cancel_requested"]},
        {"add": ["project:new"]},
        {"remove": ["project:old"]},
    ):
        with pytest.raises(Denied):
            jobs.tag(id=number, add=args.get("add"), remove=args.get("remove"))
    assert jobrun.runs(conn, jobrun.Where(parent=parent)) == [before]
    assert _thing(conn, number).tags == tags
    assert jobapi.history(conn, [number]) == history


def test_private_parent_and_link_target_are_judged_before_submit(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    theirs = content.put("memory", title="Theirs", text="t", owner="someone-else")
    hidden = content.put("todo", title="Hidden", owner="someone-else", parent=parent)
    conn.commit()
    monkeypatch.setattr(MemoryHandler, "owner_private", True)
    monkeypatch.setattr(TodoHandler, "owner_private", True)
    with pytest.raises(NotFound):
        jobs.put(job_type=WORK, parent_id=hidden.id)
    with pytest.raises(NotFound):
        jobs.put(job_type=WORK, parent_id=parent, link=f"memory:{theirs.id}")
    assert not jobrun.runs(conn, jobrun.Where(job_type=WORK))


def _record(conn: psycopg.Connection[Any], number: int) -> int:
    record = _run(conn, number).record
    assert record is not None
    return record


def _refusing(*ids: int) -> Any:
    """A request credential that admits every record but ``ids``."""
    return gate.credential(lambda kind, id: id not in ids)


def test_a_credential_is_judged_on_every_record_a_job_write_reaches(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent, tags=["project:old"])
    before = _run(conn, number)
    tags = _thing(conn, number).tags
    with _refusing(_record(conn, number)):
        for edit in (
            {"add": ["STATUS:cancel_requested"]},
            {"add": ["project:new"]},
            {"remove": ["project:old"]},
        ):
            with pytest.raises(NotFound):
                jobs.tag(id=number, add=edit.get("add"), remove=edit.get("remove"))
    with _refusing(parent), pytest.raises(NotFound):
        jobs.put(job_type=WORK, parent_id=parent)
    assert jobrun.runs(conn, jobrun.Where(parent=parent)) == [before]
    assert _thing(conn, number).tags == tags


def test_a_surface_without_the_job_kind_refuses_edits_and_submit(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
        jobs.tag(id=failed, add=["project:example"])
    with pytest.raises(NotFound):
        jobs.put(job_type=WORK, parent_id=parent)
    assert f"child-failed:{failed}" in content.get(parent)[0].tags
    runs = jobapi.runs(conn, jobapi.Where(job_type=WORK), limit=50)
    assert [run.id for run in runs] == [failed]


TOKEN = "ghp_" + "A" * 36
MISSING = 999999999


def _said(error: pytest.ExceptionInfo[Exception], number: int) -> str:
    return str(error.value).replace(str(number), "N")


def test_a_run_without_a_record_needs_an_unscoped_caller(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    bare, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent, params=WALL)
    conn.commit()
    with _refusing():
        with pytest.raises(NotFound, match=f"job id={bare} not found"):
            jobs.tag(id=bare, add=["STATUS:cancel_requested"])
    assert _run(conn, bare).state == "queued"
    jobs.tag(id=bare, add=["STATUS:cancel_requested"])
    assert _run(conn, bare).state == "cancelled"


def test_a_refused_run_answers_exactly_as_a_missing_one(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    failed = _put(jobs, parent, params=WALL)
    assert jobrun.close(conn, failed, "failed")
    queued = _put(jobs, parent)
    conn.commit()
    calls: list[tuple[str, dict[str, Any]]] = [
        ("tag", {"add": ["STATUS:cancel_requested"]}),
        ("tag", {"add": ["project:check"]}),
        ("tag", {"remove": ["project:check"]}),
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


def test_a_refused_control_writes_neither_job_nor_parent(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    for mode in ("retry", "retarget", "wake", "extend", "setting", "garden-reject"):
        with pytest.raises(Unsupported, match=mode):
            jobs.put(id=number, mode=mode)
    with pytest.raises(Unsupported, match="batch"):
        jobs.tag(id=[number], add=["project:no-change"])  # type: ignore[arg-type]
    with _refusing(parent), pytest.raises(Unsupported, match="failed"):
        jobs.tag(id=number, add=["STATUS:failed"])
    assert _run(conn, number).state == "queued"
    assert not any(
        tag.startswith("child-failed")
        for tag in bind(conn, actor=ACTOR).get(parent)[0].tags
    )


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


@pytest.mark.parametrize("operation", ["cancel", "tag", "reuse"])
def test_writes_respect_the_existing_run_scope(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    operation: str,
) -> None:
    """A record alone cannot identify which attempt a caller may name."""
    from precis.slice_reader_scope import RUN_CREDENTIAL_KIND

    conn = job_store_connection
    number = _put(jobs, parent, idem_key="scoped")
    before = _run(conn, number)
    tags = _thing(conn, number).tags
    with gate.credential(lambda kind, id: (kind, id) != (RUN_CREDENTIAL_KIND, number)):
        with pytest.raises(NotFound):
            jobs.get(id=number)
        if operation == "reuse":
            with pytest.raises(BadInput, match="idem_key is in use") as hit:
                jobs.put(job_type=WORK, parent_id=parent, idem_key="scoped")
            assert f"id={number}" not in str(hit.value)
        else:
            tag = "STATUS:cancel_requested" if operation == "cancel" else "note:change"
            with pytest.raises(NotFound):
                jobs.tag(id=number, add=[tag])
    assert _run(conn, number) == before
    assert _thing(conn, number).tags == tags
    assert jobrun.runs(conn, jobrun.Where(idem_key="scoped")) == [before]


@pytest.mark.parametrize(
    "requires",
    [{"cpu": -1}, {"cpu": True}, {"cpu": 0}, {"cpu": "1"}, {"cpu": 2**31}, {"": 1}],
)
def test_bad_resource_units_are_refused_before_enqueue(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
    requires: dict[str, Any],
) -> None:
    with pytest.raises(BadInput, match="requires"):
        jobs.put(job_type=WORK, parent_id=parent, requires=requires)
    assert jobrun.runs(job_store_connection, jobrun.Where(parent=parent)) == []


def test_repeated_cancel_records_one_transition(
    jobs: JobHandler,
    parent: int,
    job_store_connection: psycopg.Connection[Any],
) -> None:
    conn = job_store_connection
    number = _put(jobs, parent)
    jobs.tag(id=number, add=["STATUS:cancel_requested"])
    assert _run(conn, number).state == "cancelled"
    events = jobapi.history(conn, [number])
    assert events
    jobs.tag(id=number, add=["STATUS:cancelled"])
    assert jobapi.history(conn, [number]) == events
