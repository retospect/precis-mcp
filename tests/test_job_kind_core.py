"""The job kind on a copied database answers through job.run and core only.

A hub boots on a copied database with ``PRECIS_JOB_RUN=1``; the old Store
doors fail the test and the old content tables are renamed away, so a read
or write that reaches them fails too. Through the runtime a job is
submitted, read, found and listed, then cancelled; views that still read
old job rows refuse by name. Without the switch the kind is unavailable
with its reason and its handler is never built.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from mcp_dispatch_pg import Holder
from mcp_dispatch_pg.registry import link_type_put

from precis import jobapi, jobrun, tool_ledger
from precis.config import PrecisConfig
from precis.content import bind, gate
from precis.content.kinds.memory import MemoryHandler
from precis.dispatch import Hub
from precis.errors import BadInput, Denied, NotFound, Unsupported
from precis.handlers import job as job_handler
from precis.handlers._numeric_ref import NumericRefHandler
from precis.kind_gate import format_unavailable
from precis.runtime import PrecisRuntime
from precis.store import Store
from precis.store.revision_context import revision_context
from precis.testing import jobrun as fixtures
from precis.testing.content import (
    ACTOR,
    RecordingConnection,
    boot_hub,
    copied_ledger,
    forbid_old_doors,
    old_tables_renamed,
    prepare_boot,
    register_type,
    registry_rows,
)
from precis.tools.mcp_slim import fold_call
from precis.utils import surface_scope
from precis.workers import job_types
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import JobTypeSpec

job_run_enabled = fixtures.job_run_enabled
job_store_connection = fixtures.job_store_connection
pytestmark = pytest.mark.db

WORK = "core-kind-work"
OLD = re.compile(r"\b(?:refs|chunks)\b", re.IGNORECASE)


@pytest.fixture
def store(store: Store, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield store
    # The store fixture closes its pool after this one: give the real one back.
    monkeypatch.undo()


@pytest.fixture
def copied(
    store: Store,
    job_store_connection: psycopg.Connection[Any],
    job_run_enabled: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[PrecisRuntime, RecordingConnection, int]]:
    """A runtime on a copied database with the run switch on, and a parent todo."""
    conn = job_store_connection
    monkeypatch.setitem(
        job_types._REGISTRY,
        WORK,
        JobTypeSpec(
            name=WORK,
            params_schema={"type": "object"},
            compatible_executors=frozenset({"ssh_node"}),
            requires=frozenset(),
            description="Core kind work",
            dispatch=lambda *args: None,
        ),
    )
    if "todo" not in registry_rows(conn):
        register_type(conn, type="todo", code="td")
    parent = bind(conn, actor=ACTOR).put("todo", title="Parent", text="Owner")
    recording = RecordingConnection(conn)
    # The parent todo is a served kind, as on production: a submit's parent
    # passes the content gate (gr8888537), which hides an unserved kind.
    prepare_boot(monkeypatch, store, recording, enabled="memory,todo")
    copied_ledger(conn)
    hub = boot_hub(store)
    forbid_old_doors(store, monkeypatch)
    old_tables_renamed(conn)
    recording.statements.clear()
    # The pool hands out this one connection, so the tool-call ledger's own
    # commit would keep the renames and the copy ledger: skip its write, and
    # fail on any other commit inside a request.
    monkeypatch.setattr(tool_ledger, "_write", lambda store, rec: None)
    monkeypatch.setattr(
        psycopg.Connection,
        "commit",
        Mock(side_effect=AssertionError("a request committed the test transaction")),
    )
    try:
        with revision_context(actor=ACTOR):
            yield PrecisRuntime(config=PrecisConfig(), hub=hub), recording, parent.id
    finally:
        monkeypatch.undo()
        conn.rollback()


def _call(runtime: PrecisRuntime, verb: str, **args: Any) -> str:
    body, failed = runtime.dispatch_with_status(verb, args)
    assert not failed, (verb, args, body)
    return body


def _refused(runtime: PrecisRuntime, verb: str, **args: Any) -> str:
    body, failed = runtime.dispatch_with_status(verb, args)
    assert failed, (verb, args, body)
    return body


def test_submit_read_find_list_and_cancel_on_core(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
) -> None:
    runtime, recording, parent = copied
    created = _call(
        runtime,
        "put",
        kind="job",
        job_type=WORK,
        parent_id=parent,
        text="Saffron harvest",
        tags=["project:example"],
    )
    match = re.search(r"created job id=(\d+) \(STATUS:queued", created)
    assert match, created
    number = int(match.group(1))

    card = _call(runtime, "get", kind="job", id=number)
    assert f"# jo{number} — {WORK} (unlinked)" in card
    assert f"STATUS:queued · job_type={WORK} · executor=ssh_node" in card
    assert "tags: project:example" in card and "Saffron harvest" in card
    assert f"parent {parent}" in card
    assert card == _call(runtime, "get", kind="job", id=f"jo{number}")

    found = _call(runtime, "search", kind="job", q="saffron")
    assert f"jo{number} · STATUS:queued · {WORK}" in found
    assert f"jo{number}" in _call(
        runtime, "search", kind="job", tags=["project:example"]
    )
    assert f"jo{number}" not in _call(runtime, "search", kind="job", q="nothinglike")
    listed = _call(runtime, "search", kind="job")
    assert f"jo{number} · STATUS:queued" in listed
    assert f"jo{number}" in _call(runtime, "search", kind="job", job_type=WORK)
    assert f"jo{number}" in _call(runtime, "search", kind="job", status="queued")
    assert f"jo{number}" not in _call(runtime, "search", kind="job", status="failed")
    assert f"jo{number}" in _call(runtime, "get", kind="job", id="/recent")

    cancelled = _call(
        runtime, "tag", kind="job", id=number, add=["STATUS:cancel_requested"]
    )
    assert "STATUS:cancelled" in cancelled, cancelled
    after = _call(runtime, "get", kind="job", id=number)
    assert "STATUS:cancelled" in after
    assert re.search(r"- \S+ cancelled by \S+: .*agent tag", after), after
    assert f"jo{number} · STATUS:cancelled" in _call(
        runtime, "search", kind="job", status="cancelled"
    )

    assert recording.statements
    assert not any(OLD.search(s) for s in recording.statements), [
        s for s in recording.statements if OLD.search(s)
    ]


@pytest.mark.parametrize(
    ("verb", "args", "named"),
    [
        ("get", {"id": "/leases"}, "/leases"),
        ("get", {"id": "/throughput?since=24"}, "/throughput"),
        ("get", {"id": "<job>", "view": "transcript"}, "view='transcript'"),
        ("search", {"view": "parked"}, "view='parked'"),
        ("search", {"under": "td1"}, "['under']"),
        ("put", {"id": "<job>", "mode": "retry"}, "mode='retry'"),
        ("tag", {"id": "<job>", "add": ["STATUS:failed"]}, "STATUS:failed"),
        ("tag", {"id": "<job>", "prio": 2}, "prio="),
        ("link", {"id": "<job>", "target": "td1"}, "job link"),
        ("delete", {"id": "<job>"}, "job delete"),
    ],
)
def test_views_left_for_later_refuse_by_name(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    verb: str,
    args: dict[str, Any],
    named: str,
) -> None:
    runtime, recording, parent = copied
    created = _call(runtime, "put", kind="job", job_type=WORK, parent_id=parent)
    number = re.search(r"job id=(\d+)", created)
    assert number
    filled = {k: number.group(1) if v == "<job>" else v for k, v in args.items()}
    body = _refused(runtime, verb, kind="job", **filled)
    assert named in body and "not on the new layout yet" in body, body
    assert "next" in body
    assert not any(OLD.search(s) for s in recording.statements)


def test_a_type_with_an_old_store_submit_check_is_refused(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _, parent = copied
    check = Mock(side_effect=AssertionError("old store submit check ran"))
    monkeypatch.setitem(
        job_types._REGISTRY,
        WORK,
        JobTypeSpec(
            name=WORK,
            params_schema={"type": "object"},
            compatible_executors=frozenset({"ssh_node"}),
            requires=frozenset(),
            description="Checked work",
            dispatch=lambda *args: None,
            validate_submit=check,
        ),
    )
    body = _refused(runtime, "put", kind="job", job_type=WORK, parent_id=parent)
    assert f"job_type={WORK!r}" in body and "not on the new layout yet" in body
    check.assert_not_called()


HOLDER = Holder("maple", "worker", "first")
TOKEN = "ghp_" + "A" * 36


def _submit(runtime: PrecisRuntime, parent: int, text: str = "Work") -> int:
    created = _call(
        runtime, "put", kind="job", job_type=WORK, parent_id=parent, text=text
    )
    match = re.search(r"job id=(\d+)", created)
    assert match, created
    return int(match.group(1))


def test_a_worker_built_handler_sees_the_copied_layout(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child submit from a worker's context must not reach the old store."""
    runtime, recording, parent = copied
    number = _submit(runtime, parent)
    check = Mock(side_effect=AssertionError("old store submit check ran"))
    monkeypatch.setitem(
        job_types._REGISTRY,
        "core-kind-child",
        JobTypeSpec(
            name="core-kind-child",
            params_schema={"type": "object"},
            compatible_executors=frozenset({"claude_inproc"}),
            requires=frozenset(),
            description="Checked child",
            dispatch=lambda *args: None,
            validate=check,
        ),
    )
    context = DispatchContext(
        store=store,
        ref_id=number,
        title="Coordinator",
        meta={},
        set_status=Mock(),
        append_chunk=Mock(),
        set_meta=Mock(),
        record_failure=Mock(),
        is_cancel_requested=lambda: False,
    )
    with pytest.raises(Unsupported, match="not on the new layout yet"):
        context.spawn_child("core-kind-child", {})
    check.assert_not_called()
    assert not any(OLD.search(s) for s in recording.statements)


def test_the_card_shows_result_bodies_data_and_the_newest_outputs(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    runtime, recording, parent = copied
    conn = job_store_connection
    number = _submit(runtime, parent)
    assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5)) is not None
    for i in range(10):
        jobrun.result(conn, number, HOLDER, "job_summary", ACTOR, title=f"filler {i}")
    jobrun.result(
        conn,
        number,
        HOLDER,
        "job_result",
        ACTOR,
        title="Outcome",
        text="Body line one\nBody line two",
        data={"count": 1},
    )
    jobrun.result(conn, number, HOLDER, "job_result", ACTOR, data={"rows": 7})
    assert jobrun.finish(conn, number, HOLDER, "succeeded")

    card = _call(runtime, "get", kind="job", id=number)
    outputs = card.split("## outputs", 1)[1]
    assert "Outcome" in outputs and "Body line one" in outputs
    assert "Body line two" in outputs and '"count": 1' in outputs
    assert '"rows": 7' in outputs
    # Twelve outputs, ten shown: the newest, so the first two are left out.
    assert "filler 9" in outputs and "filler 2" in outputs
    assert "filler 0" not in outputs and "filler 1" not in outputs
    assert _call(runtime, "get", kind="job", id=number, view="result") == card
    assert not any(OLD.search(s) for s in recording.statements)


def test_filters_apply_to_every_match_not_only_the_first_page(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _, parent = copied
    for _ in range(3):
        _submit(runtime, parent, text="lantern")
    # A one-record page: the match that passes the filter ranks last.
    monkeypatch.setattr(job_handler, "_COPIED_FIND_CAP", 1)
    ranked = re.findall(
        r"jo(\d+) · STATUS", _call(runtime, "search", kind="job", q="lantern")
    )
    assert len(ranked) == 3, ranked
    last = int(ranked[-1])
    _call(runtime, "tag", kind="job", id=last, add=["STATUS:cancel_requested"])
    found = _call(runtime, "search", kind="job", q="lantern", status="cancelled")
    assert re.findall(r"jo(\d+) · STATUS", found) == [str(last)], found


def test_event_text_and_error_are_masked_on_the_card(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    runtime, _, parent = copied
    conn = job_store_connection
    number = _submit(runtime, parent)
    assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5)) is not None
    jobrun.event(conn, number, "job.event", "worker", {"text": f"claim: {TOKEN}\nmore"})
    assert jobrun.finish(conn, number, HOLDER, "failed", error=f"boom {TOKEN}")
    card = _call(runtime, "get", kind="job", id=number)
    assert TOKEN not in card
    assert card.count("<redacted:github token>") >= 2, card
    listed = _call(runtime, "search", kind="job", status="failed")
    assert TOKEN not in listed and "<redacted:github token>" in listed


def test_the_list_continuation_is_a_call_the_typed_tool_accepts(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
) -> None:
    runtime, _, parent = copied
    numbers = [_submit(runtime, parent) for _ in range(3)]
    first = _call(runtime, "search", kind="job", page_size=2)
    assert re.findall(r"jo(\d+) · STATUS", first) == [str(n) for n in numbers[:0:-1]]
    hint = re.search(r'"id_max": (\d+)', first)
    assert hint, first
    flat = {"page_size": 2, "id_max": int(hint.group(1))}
    folded = fold_call("search", "job", flat)
    assert folded.refusal is None, folded.refusal
    second = _call(runtime, "search", kind="job", **flat)
    assert re.findall(r"jo(\d+) · STATUS", second) == [str(numbers[0])]
    # The page= the hint used to name is refused before dispatch.
    assert fold_call("search", "job", {"page": 2}).refusal is not None


def test_status_wildcard_and_lifecycle_tags_filter_the_run(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
) -> None:
    runtime, _, parent = copied
    number = _submit(runtime, parent, text="quince")
    assert f"jo{number}" in _call(runtime, "search", kind="job", status="*")
    assert f"jo{number}" in _call(
        runtime, "search", kind="job", q="quince", tags=["STATUS:queued"]
    )
    assert f"jo{number}" not in _call(
        runtime, "search", kind="job", q="quince", tags=["STATUS:running"]
    )
    assert f"jo{number}" in _call(runtime, "search", kind="job", tags=["STATUS:queued"])


def test_recent_with_a_selector_points_at_search(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
) -> None:
    runtime, _, parent = copied
    _submit(runtime, parent)
    body = _refused(runtime, "get", kind="job", id="/recent?status=failed")
    assert "/recent takes no selectors" in body and 'search {"t": "job"' in body


# ── the content gate on every write (gr8888537) ─────────────────────────────


def _jobs(conn: psycopg.Connection[Any]) -> list[jobrun.Run]:
    return jobapi.runs(conn, jobapi.Where(job_type=WORK), limit=50)


def _door(runtime: PrecisRuntime) -> job_handler.JobHandler:
    door = runtime.hub.handler_for("job")
    assert isinstance(door, job_handler.JobHandler)
    return door


def test_a_read_only_run_can_neither_submit_nor_tag_a_job(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The door refuses without the runtime's envelope: a process declared
    read-only has no verb deny list, and the job kind declares no filing
    channel, so every write verb is refused."""
    runtime, _, parent = copied
    conn = job_store_connection
    number = _submit(runtime, parent)
    record = jobapi.get(conn, number)
    assert record is not None and record.record is not None
    before = bind(conn, actor=ACTOR).get(record.record, follow=False)[0].tags
    monkeypatch.setenv("PRECIS_MCP_READ_ONLY", "1")
    door = _door(runtime)
    with pytest.raises(Denied):
        door.put(job_type=WORK, parent_id=parent, text="more work")
    for add in (["STATUS:cancel_requested"], ["topic:mine"]):
        with pytest.raises(Denied):
            door.tag(id=number, add=add, reason="read-only")
    body = _refused(runtime, "tag", kind="job", id=number, add=["topic:mine"])
    assert "Denied" in body, body
    assert [run.id for run in _jobs(conn)] == [number]
    after = jobapi.get(conn, number)
    assert after is not None and after.state == "queued"
    assert bind(conn, actor=ACTOR).get(record.record, follow=False)[0].tags == before
    assert not jobapi.history(conn, [number], names=["retagged", "cancelled"])


def test_system_owned_tags_are_refused_on_submit_and_tag(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    runtime, _, parent = copied
    conn = job_store_connection
    number = _submit(runtime, parent)
    body = _refused(
        runtime,
        "put",
        kind="job",
        job_type=WORK,
        parent_id=parent,
        tags=["consolidated"],
    )
    assert "system-owned" in body, body
    for args in ({"add": ["retracted-premise"]}, {"remove": ["acquire"]}):
        body = _refused(runtime, "tag", kind="job", id=number, **args)
        assert "system-owned" in body, (args, body)
    assert [run.id for run in _jobs(conn)] == [number]


def test_credentials_are_masked_before_a_job_stores_them(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """A caller that reaches the door without the runtime's secret refusal
    cannot rephrase: the job keeps its text with the credential removed. An
    idem key is a lookup key, compared as written: one carrying a credential
    is refused, since two such keys would mask to one stored key."""
    runtime, _, parent = copied
    conn = job_store_connection
    door = _door(runtime)
    with pytest.raises(BadInput, match="idem_key carries a credential") as refused:
        door.put(job_type=WORK, parent_id=parent, idem_key=f"once-{TOKEN}")
    assert TOKEN not in str(refused.value)
    assert _jobs(conn) == []
    created = door.put(
        job_type=WORK,
        parent_id=parent,
        text=f"deploy with {TOKEN}",
        # ``pass`` is copied into the run's share_key by the mint stamps.
        params={"note": f"key {TOKEN}", "pass": TOKEN},
        idem_key="once",
    )
    number = created.ref_id
    assert isinstance(number, int), created.body
    run = jobapi.get(conn, number)
    assert run is not None and run.record is not None
    (record,) = bind(conn, actor=ACTOR).get(run.record, follow=False)
    assert TOKEN not in (record.text or "") and "<redacted" in (record.text or "")
    for stored in (run.params, run.share_key):
        assert TOKEN not in str(stored) and "<redacted" in str(stored), stored
    assert run.idem_key == "once"
    assert TOKEN not in str(run.data), run.data
    door.tag(id=number, add=["topic:deploy"], reason=f"because {TOKEN}")
    (retagged,) = jobapi.history(conn, [number], names=["retagged"])
    assert TOKEN not in str(retagged.payload), retagged.payload
    assert "<redacted" in str(retagged.payload)


def test_a_submit_cannot_reach_a_record_its_caller_may_not_read(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another owner's record, a record of a kind this layout does not
    serve, and a record the request's credential does not admit answer as
    absent, as a link target and as a parent; nothing is written."""
    runtime, _, parent = copied
    conn = job_store_connection
    if "anki" not in registry_rows(conn):
        register_type(conn, type="anki", code="ak")
    if "related-to" not in registry_rows(conn, links=True):
        link_type_put(conn, slug="related-to")
    content = bind(conn, actor=ACTOR)
    card = content.put("anki", title="Card", text="private", owner="someone-else")
    theirs = content.put("memory", title="Theirs", text="theirs", owner="someone-else")
    shared = content.put("memory", title="Shared", text="shared")
    monkeypatch.setattr(MemoryHandler, "owner_private", True)
    for target in (card.id, theirs.id):
        body = _refused(
            runtime, "put", kind="job", job_type=WORK, parent_id=parent, link=target
        )
        assert "not found" in body and "anki" not in body, body
    body = _refused(runtime, "put", kind="job", job_type=WORK, parent_id=theirs.id)
    assert "not found" in body and "memory" not in body, body
    # The credential is judged per id: admitting the parent does not pass
    # the link target, and admitting the link target does not pass the parent.
    with gate.credential(lambda kind, id: id != shared.id):
        body = _refused(
            runtime, "put", kind="job", job_type=WORK, parent_id=parent, link=shared.id
        )
    assert "not found" in body, body
    with gate.credential(lambda kind, id: id != parent):
        body = _refused(
            runtime, "put", kind="job", job_type=WORK, parent_id=parent, link=shared.id
        )
    assert "not found" in body, body
    assert _jobs(conn) == []
    assert not content.links(shared.id, incoming=True)
    # The same submit, linking a record the caller may read, is written; a
    # bare int link= is its idem key, stored as the run's text column.
    _call(runtime, "put", kind="job", job_type=WORK, parent_id=parent, link=shared.id)
    (run,) = _jobs(conn)
    assert run.idem_key == str(shared.id)


def test_a_tag_judges_the_job_record_through_the_gate(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tag door asks the gate about the job's own record: on a surface
    that gates the job kind off, a caller reaching the door directly is
    refused and nothing changes. (A job record has no owner: job.put stores
    none, so the owner rule is proven on the records a submit reaches.)"""
    runtime, _, parent = copied
    conn = job_store_connection
    number = _submit(runtime, parent)
    run = jobapi.get(conn, number)
    assert run is not None and run.record is not None
    door = _door(runtime)
    with monkeypatch.context() as gated_off:
        gated_off.setattr(
            surface_scope, "surface_disabled_kinds", lambda: frozenset({"job"})
        )
        for add in (["topic:hidden"], ["STATUS:cancel_requested"]):
            with pytest.raises(NotFound):
                door.tag(id=number, add=add)
        # A new job has no record to judge yet: the surface still refuses it.
        with pytest.raises(NotFound):
            door.put(job_type=WORK, parent_id=parent)
    # A credential that does not admit the job's own record refuses the tag
    # and the cancel, though it admits every other record.
    with gate.credential(lambda kind, id: id != run.record):
        for add in (["topic:hidden"], ["STATUS:cancel_requested"]):
            with pytest.raises(NotFound):
                door.tag(id=number, add=add)
    assert [run.id for run in _jobs(conn)] == [number]
    tags = bind(conn, actor=ACTOR).get(run.record, follow=False)[0].tags
    assert "topic:hidden" not in tags
    after = jobapi.get(conn, number)
    assert after is not None and after.state == "queued"
    door.tag(id=number, add=["topic:shown"])
    assert (
        "topic:shown" in bind(conn, actor=ACTOR).get(run.record, follow=False)[0].tags
    )


def test_a_scoped_caller_cannot_cancel_a_run_without_a_record(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """A run with no record gives a credential nothing to judge: a caller
    bound to one is refused it as missing (no affirmative decision, no
    write); only an unscoped caller cancels it."""
    runtime, _, parent = copied
    conn = job_store_connection
    number, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    door = _door(runtime)
    with gate.credential(lambda kind, id: True):
        with pytest.raises(NotFound, match=f"job id={number} not found"):
            door.tag(id=number, add=["STATUS:cancel_requested"])
    after = jobapi.get(conn, number)
    assert after is not None and after.state == "queued"
    assert not jobapi.history(conn, [number], names=["cancelled"])
    door.tag(id=number, add=["STATUS:cancel_requested"])
    after = jobapi.get(conn, number)
    assert after is not None and after.state == "cancelled"


def test_a_legacy_kind_skipped_for_a_missing_root_keeps_the_layout_reason(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("PRECIS_ROOT", "PRECIS_ROOTS", "PRECIS_MD_ROOTS"):
        monkeypatch.delenv(name, raising=False)
    prepare_boot(monkeypatch, store, content_db, enabled="memory")
    copied_ledger(content_db)
    hub = boot_hub(store)
    assert hub.loadabilities["markdown"].reason == "not on the new layout yet"


def test_a_hand_built_hub_reads_the_copy_ledger(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare_boot(monkeypatch, store, content_db, enabled="memory")
    assert Hub(store=store).copied() is False
    copied_ledger(content_db)
    assert Hub(store=store).copied() is True


def test_without_the_run_switch_the_kind_is_unavailable_and_never_built(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PRECIS_JOB_RUN", raising=False)
    prepare_boot(monkeypatch, store, content_db, enabled="memory")
    copied_ledger(content_db)
    base = Mock(side_effect=AssertionError("job handler constructed"))
    real = NumericRefHandler.__init__

    def guarded(self: NumericRefHandler, *, hub: Any) -> None:
        if self.kind == "job":
            base()
        real(self, hub=hub)

    monkeypatch.setattr(NumericRefHandler, "__init__", guarded)
    hub = boot_hub(store)
    assert hub.handler_for("job") is None
    verdict = hub.loadabilities["job"]
    assert not verdict.loaded
    assert verdict.reason == "needs PRECIS_JOB_RUN=1 on a copied database"
    assert "job (needs PRECIS_JOB_RUN=1 on a copied database)" in (
        format_unavailable(hub.loadabilities)
    )
    base.assert_not_called()
    runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
    body, failed = runtime.dispatch_with_status("get", {"kind": "job", "id": 1})
    assert failed and "PRECIS_JOB_RUN=1" in body
