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
    assert card == _call(runtime, "get", id=f"jo{number}")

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
    from precis import liveness
    from precis.workers import claim_holds

    monkeypatch.setattr(
        liveness, "worker_identity", lambda: (HOLDER.boot, HOLDER.process, HOLDER.host)
    )
    taken = jobrun.take(job_store_connection, number, HOLDER, timedelta(minutes=5))
    assert taken is not None
    context = DispatchContext(
        store=store,
        ref_id=number,
        title="Coordinator",
        meta=claim_holds.metadata(taken),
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


def test_short_prompt_uses_job_writer_and_full_result_view(
    copied, job_store_connection
):
    runtime, _, parent = copied
    conn = job_store_connection
    fields = dict(kind="job", job_type="llm_task", parent_id=parent)
    assert "unknown params" in _refused(
        runtime, "put", **fields, params={"prompt": "sum", "url": "elsewhere"}
    )
    assert "omit requires" in _refused(
        runtime, "put", **fields, params={"prompt": "sum"}, requires={"other": 1}
    )
    _call(runtime, "put", **fields, params={"prompt": "sum", "target_node": "maple"})
    [run] = jobrun.runs(conn, jobrun.Where(job_type=["llm_task"]))
    assert run.target_host == "maple"
    assert jobrun.take(conn, run.id, HOLDER, timedelta(minutes=5))
    jobrun.result(
        conn,
        run.id,
        HOLDER,
        "job_result",
        ACTOR,
        title="Answer",
        text="abc " * 200 + "end-marker",
    )
    assert jobrun.finish(conn, run.id, HOLDER, "succeeded")
    assert "end-marker" not in _call(runtime, "get", kind="job", id=run.id)
    assert "end-marker" in _call(runtime, "get", kind="job", id=run.id, view="result")


def test_session_submit_checks_offers_and_restricts_job_types(copied, monkeypatch):
    from precis.workers import fleet

    runtime, _, parent = copied
    fields = dict(kind="job", parent_id=parent)
    monkeypatch.setenv("PRECIS_JOB_LLM_ONLY", "1")
    assert "only short LLM" in _refused(runtime, "put", **fields, job_type=WORK)
    fields["job_type"] = "llm_task"
    for prompt in [" ", "x" * 8193]:
        assert "nonempty" in _refused(
            runtime, "put", **fields, params={"prompt": prompt}
        )
    worker = fleet.Worker("maple", 30, "v1", ("llm_task",), "tiny", 1, 0, False)
    monkeypatch.setattr(fleet, "snapshot", lambda conn: (worker,))
    report = _call(runtime, "get", kind="job", id="/workers")
    assert "maple" in report and "Busy" in report
    assert "No eligible" in _refused(
        runtime, "put", **fields, params={"prompt": "sum", "target_node": "oak"}
    )
    assert "queued" in _call(runtime, "put", **fields, params={"prompt": "sum"})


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
    # The run filters choose the candidates before the ranking budget is
    # spent: a scan budget smaller than the matches still reaches the
    # last-ranked one through the narrowing the page recommends.
    monkeypatch.setattr(job_handler, "_COPIED_SCAN_CAP", 2)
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


def test_native_job_door_accepts_job_ids_and_refuses_record_mutations(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
) -> None:
    runtime, recording, _ = copied
    door = _door(runtime)
    assert [door._copied_id(value) for value in (17, "17", "job:17", "jo17")] == [
        17
    ] * 4
    for bad in (None, False, "td17", "jc17", "broken", [17]):
        with pytest.raises(BadInput):
            door._copied_id(bad)
    selectors: list[int | list[int | str]] = [17, [17]]
    for selector in selectors:
        with pytest.raises(Unsupported, match="job link"):
            door.link(id=selector, target="td1")
        with pytest.raises(BadInput, match="does not accept"):
            door.link(id=selector, target="td1", reason="never stored")
    with pytest.raises(Unsupported, match="job delete"):
        door.delete(id=17, dry_run=True)
    assert not any(OLD.search(s) for s in recording.statements)


UNAVAILABLE_PLAN = "unknown job_type 'plan_dispatch'"


def test_archived_plan_pass_cannot_submit_on_core(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """A missing provider cannot schedule work by the old service name."""
    runtime, recording, parent = copied
    body = _refused(
        runtime, "put", kind="job", job_type="plan_dispatch", parent_id=parent
    )
    assert UNAVAILABLE_PLAN in body
    assert not jobapi.runs(
        job_store_connection, jobapi.Where(job_type="plan_dispatch"), limit=5
    )
    assert not any(OLD.search(s) for s in recording.statements)


@pytest.mark.parametrize("roots", [[], [4]], ids=repr)
def test_a_plan_dispatch_with_roots_is_refused_on_core(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    roots: list[int],
) -> None:
    """A roots parameter cannot reactivate an archived type."""
    runtime, recording, parent = copied
    body = _refused(
        runtime,
        "put",
        kind="job",
        job_type="plan_dispatch",
        parent_id=parent,
        params={"roots": roots},
    )
    assert UNAVAILABLE_PLAN in body, body
    assert "old store" not in body, body
    assert not jobapi.runs(
        job_store_connection, jobapi.Where(job_type="plan_dispatch"), limit=5
    )
    assert not any(OLD.search(s) for s in recording.statements), [
        s for s in recording.statements if OLD.search(s)
    ]


@pytest.mark.parametrize("marked", [False, True], ids=["tracking", "plan-root"])
def test_a_plan_dispatch_naming_a_tree_writes_nothing_on_core(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    marked: bool,
) -> None:
    """Both a tracking tree and a named plan root remain untouched."""
    from precis.todocore.plan import ROOT_TAG

    runtime, recording, _ = copied
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    tags = ["STATUS:open", ROOT_TAG] if marked else ["STATUS:open"]
    tree = content.put("todo", title="Tracking", text="t", tags=tags)
    child = content.put(
        "todo", title="Child", text="c", parent=tree.id, tags=["STATUS:open"]
    )
    before = {i: content.get(i, follow=False)[0].tags for i in (tree.id, child.id)}
    recording.statements.clear()
    body = _refused(
        runtime,
        "put",
        kind="job",
        job_type="plan_dispatch",
        parent_id=tree.id,
        params={"roots": [tree.id]},
    )
    assert UNAVAILABLE_PLAN in body, body
    assert not jobapi.runs(conn, jobapi.Where(job_type="plan_dispatch"), limit=5)
    assert not jobapi.runs(conn, jobapi.Where(job_type="run_slice"), limit=5)
    writes = re.compile(r"^\s*(?:INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
    assert not [s for s in recording.statements if writes.search(s)]
    after = {i: content.get(i, follow=False)[0].tags for i in (tree.id, child.id)}
    assert after == before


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


# ── the content gate on every read (gr8888668, gr8888667) ──────────────────

MISSING = 999999999


def _record_of(conn: psycopg.Connection[Any], number: int) -> int:
    run = jobapi.get(conn, number)
    assert run is not None and run.record is not None
    return run.record


def _as_missing(runtime: PrecisRuntime, number: int, **args: Any) -> None:
    """The refusal for ``number`` reads exactly as the one for a missing id."""
    hidden = _refused(runtime, "get", kind="job", id=number, **args)
    missing = _refused(runtime, "get", kind="job", id=MISSING, **args)
    assert hidden.replace(str(number), "N") == missing.replace(str(MISSING), "N")


def _kinds(judge: Any) -> Any:
    """A credential that judges by kind (personal, capability), not by run:
    it reads the full card, judged as reached."""
    from precis.tools import core as tools_core

    return tools_core.CredentialReads(judge, by_run=False)


def _has_card(body: str, number: int) -> bool:
    """Whether ``body`` holds the card of run ``number``, full or scoped."""
    return re.search(rf"^# jo{number}(?: |$)", body, re.MULTILINE) is not None


def _rows(body: str) -> list[int]:
    return [int(n) for n in re.findall(r"jo(\d+) · STATUS", body)]


def test_every_read_shows_a_credential_only_the_jobs_it_admits(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """Card, view=result, a batch, /recent, the plain list, the filters, a
    words search and a tag search: a run whose record the credential
    refuses answers as a missing id where it was named, and leaves no row,
    count or continuation where a query produced it."""
    runtime, _, parent = copied
    conn = job_store_connection
    shown = _submit(runtime, parent, text="marigold shown")
    hidden = _submit(runtime, parent, text="marigold hidden")
    _call(runtime, "tag", kind="job", id=hidden, add=["topic:marigold"])
    _call(runtime, "tag", kind="job", id=shown, add=["topic:marigold"])
    refused = _record_of(conn, hidden)
    with gate.credential(lambda kind, id: id != refused):
        assert _has_card(_call(runtime, "get", kind="job", id=shown), shown)
        _as_missing(runtime, hidden)
        _as_missing(runtime, hidden, view="result")
        batch = runtime.dispatch_with_status(
            "get", {"kind": "job", "id": [shown, hidden]}
        )[0]
        assert _has_card(batch, shown) and "marigold hidden" not in batch
        assert f"job id={hidden} not found" in batch, batch
        for body in (
            _call(runtime, "get", kind="job", id="/recent"),
            _call(runtime, "search", kind="job"),
            _call(runtime, "search", kind="job", status="queued"),
            _call(runtime, "search", kind="job", job_type=WORK),
            _call(runtime, "search", kind="job", q="marigold"),
            _call(runtime, "search", kind="job", tags=["topic:marigold"]),
        ):
            assert _rows(body) == [shown], body
            assert "1 job(s)" in body and f"jo{hidden}" not in body, body
        # One row a page: the hidden run leaves no second page.
        for body in (
            _call(runtime, "search", kind="job", page_size=1),
            _call(runtime, "search", kind="job", q="marigold", page_size=1),
        ):
            assert _rows(body) == [shown] and "id_max" not in body, body
            assert "more matches" not in body, body
    unscoped = _rows(_call(runtime, "search", kind="job", q="marigold"))
    assert sorted(unscoped) == sorted([shown, hidden])


def test_a_page_is_filled_from_the_runs_the_caller_may_read(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """Hidden runs above the readable ones do not shorten the page."""
    runtime, _, parent = copied
    conn = job_store_connection
    older = [_submit(runtime, parent) for _ in range(2)]
    newer = [_submit(runtime, parent) for _ in range(4)]
    refused = {_record_of(conn, n) for n in newer}
    with gate.credential(lambda kind, id: id not in refused):
        body = _call(runtime, "search", kind="job", page_size=2)
    assert _rows(body) == older[::-1], body


def test_a_card_names_no_parent_the_caller_may_not_read(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
) -> None:
    """The parent is a record the card reaches: named only when readable."""
    runtime, _, parent = copied
    number = _submit(runtime, parent)
    with gate.credential(_kinds(lambda kind, id: id != parent)):
        card = _call(runtime, "get", kind="job", id=number)
    assert f"parent {parent}" not in card, card
    assert f"parent {parent}" in _call(runtime, "get", kind="job", id=number)


def test_a_scoped_caller_reads_no_run_without_a_record(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """A recordless run gives a credential nothing to judge: even one that
    admits every record gets it as missing, and no list shows it; an
    unscoped caller reads it."""
    runtime, _, parent = copied
    conn = job_store_connection
    number, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    with gate.credential(lambda kind, id: True):
        _as_missing(runtime, number)
        for body in (
            _call(runtime, "get", kind="job", id="/recent"),
            _call(runtime, "search", kind="job"),
        ):
            assert number not in _rows(body), body
    assert _has_card(_call(runtime, "get", kind="job", id=number), number)
    assert number in _rows(_call(runtime, "search", kind="job"))


def test_a_surface_without_the_job_kind_reads_no_job(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, _, parent = copied
    number = _submit(runtime, parent, text="hollyhock")
    door = _door(runtime)
    monkeypatch.setattr(
        surface_scope, "surface_disabled_kinds", lambda: frozenset({"job"})
    )
    with pytest.raises(NotFound, match=f"job id={number} not found"):
        door.get(id=number)
    assert number not in _rows(door.search().body)
    assert number not in _rows(door.search(q="hollyhock").body)


def _slice_grant(
    runtime: PrecisRuntime, monkeypatch: pytest.MonkeyPatch, *refs: str
) -> None:
    """Stamp the request as a reader slice grant naming ``refs``."""
    from precis import slice_tokens
    from precis.tools import core as tools_core

    stamp = {
        slice_tokens.SCOPE_SLICE_ID: "td1j9",
        slice_tokens.SCOPE_GRANT_SCOPE: "reader",
        slice_tokens.SCOPE_GRANT_REFS: refs,
    }
    monkeypatch.setattr(tools_core, "_get_runtime", lambda: runtime)
    monkeypatch.setattr(tools_core, "_asgi_scope", lambda ctx: stamp)


def _tool(verb: str, payload: dict[str, Any]) -> tuple[str, bool]:
    """One call through the transport, under the request guard's binding."""
    from precis.tools import core as tools_core

    with tools_core.request_credential(None):
        result = tools_core._dispatch_as_user(verb, payload)
    if isinstance(result, str):
        return result, False
    return result.content[0].text, bool(result.isError)


def test_a_slice_grant_names_a_job_by_its_run_number(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant names a run as users do (jo N): it reads that run's card,
    by number and by handle; another run, a batch holding one, a list, a
    search, and a recordless run the grant names are all refused."""
    runtime, _, parent = copied
    conn = job_store_connection
    granted = _submit(runtime, parent, text="peony granted")
    other = _submit(runtime, parent, text="peony other")
    recordless, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    _slice_grant(runtime, monkeypatch, f"jo{granted}", f"jo{recordless}")
    for named in (granted, f"jo{granted}"):
        body, failed = _tool("get", {"kind": "job", "id": named})
        assert not failed and _has_card(body, granted), body
    payloads: list[dict[str, Any]] = [
        {"kind": "job", "id": other},
        {"kind": "job", "id": [granted, other]},
        {"kind": "job", "id": "/recent"},
        {"kind": "job", "id": recordless},
    ]
    for payload in payloads:
        body, failed = _tool("get", payload)
        assert failed and "peony other" not in body, (payload, body)
    body, failed = _tool("get", {"kind": "job", "id": recordless})
    assert f"job id={recordless} not found" in body, body
    body, failed = _tool("search", {"kind": "job", "q": "peony"})
    assert failed and f"jo{granted}" not in body, body


def test_a_granted_run_reaches_the_record_its_own_row_names(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The credential is asked about a job's record; a grant's jo N is
    translated through run N's own row, never taken as a record id. A
    granted run admits its record and no other; a jo N that names no run
    (here a todo's id) and a recordless run admit nothing."""
    from precis.tools import core as tools_core

    runtime, _, parent = copied
    conn = job_store_connection
    granted = _submit(runtime, parent)
    other = _submit(runtime, parent)
    recordless, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    _slice_grant(runtime, monkeypatch, f"jo{granted}", f"jo{parent}", f"jo{recordless}")
    reads = tools_core._credential_reads(None)
    assert reads is not None
    assert reads("job", _record_of(conn, granted))
    assert not reads("job", _record_of(conn, other))
    assert not reads("job", parent)
    assert not reads("job", recordless)


# ── review round 1 (codex 76d43af91) ────────────────────────────────────────


def test_a_grant_on_one_attempt_reaches_no_other_attempt_of_its_job(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retry keeps its predecessor's record under a new run number. A
    grant naming only the retry reads the retry, with its own outputs, and
    nothing of the first attempt: not its card, not "retry of" on the
    retry's card."""
    runtime, _, parent = copied
    conn = job_store_connection
    first = _submit(runtime, parent, text="aster first")
    assert jobrun.close(conn, first, "failed", error="first try")
    second = jobrun.retry(conn, first, ACTOR)
    assert second != first and _record_of(conn, second) == _record_of(conn, first)
    assert f"retry of jo{first}" in _call(runtime, "get", kind="job", id=second)
    _slice_grant(runtime, monkeypatch, f"jo{second}")
    body, failed = _tool("get", {"kind": "job", "id": second})
    assert not failed and _has_card(body, second), body
    assert f"jo{first}" not in body, body
    body, failed = _tool("get", {"kind": "job", "id": first})
    assert failed and "first try" not in body, body
    # Past the boundary too: the door refuses the first attempt by number.
    from precis.tools import core as tools_core

    door = _door(runtime)
    with tools_core.request_credential(None):
        with pytest.raises(NotFound, match=f"job id={first} not found"):
            door.get(id=first)


def test_an_event_filed_on_a_record_the_caller_may_not_read_is_not_shown(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
) -> None:
    """An event may carry another record than the run's (a parent's halt
    assessment): it is judged on that record before any part of it is
    shown. A scoped caller sees no event payload note at all; an unscoped
    one sees both."""
    runtime, _, parent = copied
    conn = job_store_connection
    number = _submit(runtime, parent)
    jobrun.event(
        conn, number, "job.attempt", "worker", {"note": "verbena"}, record=parent
    )
    jobrun.event(conn, number, "job.event", "worker", {"text": "foxglove"})
    with gate.credential(_kinds(lambda kind, id: id != parent)):
        card = _call(runtime, "get", kind="job", id=number)
    assert "job.attempt" not in card and "verbena" not in card, card
    assert "job.event by worker" in card and "foxglove" not in card, card
    with gate.credential(_kinds(lambda kind, id: True)):
        card = _call(runtime, "get", kind="job", id=number)
    assert "job.attempt by worker" in card and "verbena" not in card, card
    card = _call(runtime, "get", kind="job", id=number)
    assert "verbena" in card and "foxglove" in card, card


def test_a_retired_parent_is_named_only_through_a_readable_successor(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The card names a parent only where the parent's own get answers: a
    parent retired after submission is not named; one replaced by a live
    successor of its kind is named while the caller may read the successor;
    an owner_private parent of another owner is not named."""
    from precis.content.kinds.todo import TodoHandler

    runtime, _, parent = copied
    conn = job_store_connection
    content = bind(conn, actor=ACTOR)
    number = _submit(runtime, parent)
    assert f"parent {parent}" in _call(runtime, "get", kind="job", id=number)
    successor = content.put("todo", title="Successor")
    content.retire(parent, replaced_by=successor.id)
    assert f"parent {parent}" in _call(runtime, "get", kind="job", id=number)
    with gate.credential(_kinds(lambda kind, id: id != successor.id)):
        card = _call(runtime, "get", kind="job", id=number)
    assert f"parent {parent}" not in card, card
    other_parent = content.put("todo", title="Plain parent")
    plain = _submit(runtime, other_parent.id)
    content.retire(other_parent.id)
    card = _call(runtime, "get", kind="job", id=plain)
    assert f"parent {other_parent.id}" not in card, card
    theirs = content.put("todo", title="Theirs", owner="someone-else")
    owned = _submit(runtime, theirs.id)
    assert f"parent {theirs.id}" in _call(runtime, "get", kind="job", id=owned)
    monkeypatch.setattr(TodoHandler, "owner_private", True)
    card = _call(runtime, "get", kind="job", id=owned)
    assert f"parent {theirs.id}" not in card, card


def test_a_listing_judges_a_bounded_window_and_always_says_how_to_narrow(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who may read few runs does not scan the table: a listing
    reads at most the scan budget. A page that is not filled says how to
    narrow, the same words whether runs were hidden or there were none."""
    runtime, _, parent = copied
    conn = job_store_connection
    older = _submit(runtime, parent, text="tansy")
    newer = [_submit(runtime, parent, text="tansy") for _ in range(4)]
    refused = {_record_of(conn, n) for n in newer}
    monkeypatch.setattr(job_handler, "_COPIED_SCAN_CAP", 3)
    limits: list[int | None] = []
    real = jobapi.runs

    def counting(*args: Any, **kwargs: Any) -> Any:
        limits.append(kwargs.get("limit"))
        return real(*args, **kwargs)

    monkeypatch.setattr(jobapi, "runs", counting)
    with gate.credential(lambda kind, id: id not in refused):
        hidden = _call(runtime, "search", kind="job", job_type=WORK)
        searched = _call(runtime, "search", kind="job", q="tansy")
    assert older not in _rows(hidden) and _rows(hidden) == [], hidden
    assert limits and max(x or 0 for x in limits) <= 3, limits
    assert len(_rows(searched)) <= 1, searched
    hint = "only the newest 3 matching runs are read"
    assert hint in hidden
    assert "only the 3 best-ranked matching jobs are read" in searched
    empty = _call(runtime, "search", kind="job", job_type=WORK, status="failed")
    assert _rows(empty) == [] and hint in empty


# ── review round 2 (codex aa14f66cd) ────────────────────────────────────────


#: The card's one line in place of outputs under a run grant (rule C).
WITHHELD = "outputs are not shown under a run grant yet"


def test_a_run_grant_is_shown_no_outputs_only_that_they_are_withheld(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinator rule C: an output does not record the run that produced
    it. Another run files a result under the destination job's record, once
    with a record of its own and once without one; a grant covering only
    the destination job reads its card with no output at all, a retry's
    included, and one line saying outputs are withheld (also on a card
    with no outputs). An unscoped caller sees every output."""
    from precis.tools import core as tools_core

    runtime, _, parent = copied
    conn = job_store_connection
    destination = _submit(runtime, parent)
    bare = _submit(runtime, parent)
    record = _record_of(conn, destination)
    producer = _submit(runtime, parent)
    recordless, _ = jobrun.put(conn, WORK, "ssh_node", ACTOR, parent=parent)
    for number, title in ((producer, "Larkspur"), (recordless, "Cornflower")):
        assert jobrun.take(conn, number, HOLDER, timedelta(minutes=5)) is not None
        jobrun.result(
            conn, number, HOLDER, "job_result", ACTOR, title=title, under=record
        )
    assert jobrun.close(conn, destination, "failed", error="first try")
    retry = jobrun.retry(conn, destination, ACTOR)
    assert jobrun.take(conn, retry, HOLDER, timedelta(minutes=5)) is not None
    jobrun.result(conn, retry, HOLDER, "job_result", ACTOR, title="Bellflower")
    unscoped = _call(runtime, "get", kind="job", id=destination)
    for title in ("Larkspur", "Cornflower", "Bellflower"):
        assert title in unscoped, unscoped
    assert WITHHELD not in unscoped
    door = _door(runtime)
    for granted, number in (
        # Every attempt of the destination granted: the other producers'
        # results are still not its own.
        ((f"jo{destination}", f"jo{retry}"), destination),
        ((f"jo{destination}",), destination),
        ((f"jo{bare}",), bare),
    ):
        _slice_grant(runtime, monkeypatch, *granted)
        with tools_core.request_credential(None):
            card = door.get(id=number).body
        assert _has_card(card, number), card
        for title in ("Larkspur", "Cornflower", "Bellflower"):
            assert title not in card, (granted, card)
        assert "## outputs" not in card, card
        assert WITHHELD in card, card
    # A credential that judges by kind (personal, capability) is not a run
    # grant; one that does not say which it is is taken as one.
    kinds = tools_core.CredentialReads(lambda kind, id: True, by_run=False)
    with gate.credential(kinds):
        assert "Larkspur" in _call(runtime, "get", kind="job", id=destination)
    with gate.credential(lambda kind, id: True):
        card = _call(runtime, "get", kind="job", id=destination)
    assert "Larkspur" not in card and WITHHELD in card


# ── review round 4: the run-scoped card is an allow-list ────────────────────


def _labels(card: str) -> set[str]:
    """The label of every line of a scoped card."""
    found: set[str] = set()
    for line in card.splitlines():
        if line.startswith("# jo"):
            found.add("# jo")
        elif line.startswith("## timeline"):
            found.add("## timeline")
        elif line.startswith("- "):
            found.add("-")
        elif line == WITHHELD:
            found.add(WITHHELD)
        else:
            found.add(line.split(":", 1)[0])
    return found


def test_a_run_grant_reads_a_card_built_from_the_allow_list_only(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant on a retry reads a card whose lines are exactly the allow-
    list: no attempt ordinal or "retry of", no parent, no executor, origin
    or priority, no record text, no outputs, no event on another record and
    no gap where one was: the newest 20 are counted after that filter."""
    from precis.tools import core as tools_core

    runtime, _, parent = copied
    conn = job_store_connection
    first = _submit(runtime, parent, text="snapdragon request")
    assert jobrun.close(conn, first, "failed", error="first try")
    retry = jobrun.retry(conn, first, ACTOR)
    for i in range(job_handler._COPIED_TIMELINE):
        jobrun.event(conn, retry, f"own.step{i}", "worker", {"text": "x"})
    jobrun.event(conn, retry, "parent.assessed", "worker", {}, record=parent)
    assert jobrun.close(conn, retry, "failed", error="second try")
    full = _call(runtime, "get", kind="job", id=retry)
    assert "attempt 2" in full and f"retry of jo{first}" in full, full
    _slice_grant(runtime, monkeypatch, f"jo{retry}")
    door = _door(runtime)
    with tools_core.request_credential(None):
        card = door.get(id=retry).body
    for absent in (
        "attempt",
        "retry of",
        "parent",
        "executor",
        "origin",
        "prio",
        "snapdragon",
        "## outputs",
        "parent.assessed",
        "worker",
    ):
        assert absent not in card, (absent, card)
    assert not re.search(rf"jo{first}\b", card), card
    events = [line for line in card.splitlines() if line.startswith("- ")]
    assert len(events) == job_handler._COPIED_TIMELINE, card
    assert "state: failed" in card, card
    assert "error" not in card and "second try" not in card, card
    # Every line carries a label of the allow-list, and every label is used.
    assert _labels(card) == set(job_handler.SCOPED_CARD_LABELS), card
    assert card.splitlines()[0] == f"# jo{retry}", card


# ── closing round: the scoped card shows nothing derived from run.error ─────


def _scoped_read(runtime: PrecisRuntime, number: int) -> str:
    from precis.tools import core as tools_core

    with tools_core.request_credential(None):
        return _door(runtime).get(id=number).body


def _set_error(conn: psycopg.Connection[Any], number: int, error: str | None) -> None:
    conn.execute("UPDATE job.run SET error = %s WHERE id = %s", (error, number))


def _assert_error_blind(
    runtime: PrecisRuntime,
    conn: psycopg.Connection[Any],
    number: int,
    parent: int,
    leaked: str,
) -> None:
    """The scoped card is byte-identical whatever the run's error says."""
    card = _scoped_read(runtime, number)
    for absent in ("error", leaked, f"td{parent}", f"todo {parent}", "STATUS"):
        assert absent not in card, (absent, card)
    assert _labels(card) == set(job_handler.SCOPED_CARD_LABELS), card
    for other in (None, "", "plain", f"todo {parent + 1} is closed (STATUS:done)"):
        _set_error(conn, number, other)
        assert _scoped_read(runtime, number) == card, (other, card)


def test_a_child_grant_reads_no_owner_reason_from_a_cancel(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """owner_hold.cancel_queued copies the owner's reason into each queued
    child's error. A grant on the child alone reads that it is cancelled,
    never why the owner was closed."""
    from precis.jobrun import owner_hold

    runtime, _, parent = copied
    conn = job_store_connection
    child = _submit(runtime, parent)
    reason = f"td{parent} closed STATUS:won't-do by the owner"
    assert child in owner_hold.cancel_queued(conn, [parent], reason)
    run = jobapi.get(conn, child)
    assert run is not None and run.error == reason and run.state == "cancelled"
    _slice_grant(runtime, monkeypatch, f"jo{child}")
    card = _scoped_read(runtime, child)
    assert "state: cancelled" in card, card
    _assert_error_blind(runtime, conn, child, parent, "won't-do")


def test_a_child_grant_reads_no_todo_status_from_a_slice_rejection(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    job_store_connection: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stored failure reason can mention the parent and its terminal status."""
    runtime, _, parent = copied
    conn = job_store_connection
    child = _submit(runtime, parent)
    reason = f"run_slice: todo {parent} is closed (STATUS:won't-do)"
    assert jobrun.close(conn, child, "failed", error=reason)
    _slice_grant(runtime, monkeypatch, f"jo{child}")
    card = _scoped_read(runtime, child)
    assert "state: failed" in card, card
    _assert_error_blind(runtime, conn, child, parent, "won't-do")


def test_an_id_max_continuation_reads_no_more_than_the_scan_budget(
    copied: tuple[PrecisRuntime, RecordingConnection, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The id_max bound is part of the run query: the newer runs above it
    are never read, however many there are."""
    runtime, _, parent = copied
    numbers = [_submit(runtime, parent) for _ in range(5)]
    monkeypatch.setattr(job_handler, "_COPIED_SCAN_CAP", 2)
    limits: list[int | None] = []
    real = jobapi.runs

    def counting(*args: Any, **kwargs: Any) -> Any:
        limits.append(kwargs.get("limit"))
        return real(*args, **kwargs)

    monkeypatch.setattr(jobapi, "runs", counting)
    body = _call(runtime, "search", kind="job", page_size=1, id_max=numbers[1])
    assert _rows(body) == [numbers[1]], body
    assert limits and max(x or 0 for x in limits) <= 2, limits


def test_an_archived_kind_is_absent_even_without_a_configured_root(
    store: Store,
    content_db: psycopg.Connection[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("PRECIS_ROOT", "PRECIS_ROOTS", "PRECIS_MD_ROOTS"):
        monkeypatch.delenv(name, raising=False)
    prepare_boot(monkeypatch, store, content_db, enabled="memory")
    copied_ledger(content_db)
    hub = boot_hub(store)
    assert "markdown" not in hub.loadabilities
    assert hub.handler_for("markdown") is None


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
    monkeypatch.setattr(
        job_handler.JobHandler,
        "store",
        property(None, lambda self, value: base()),
        raising=False,
    )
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
