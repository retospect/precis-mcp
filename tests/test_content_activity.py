"""An activity log is attributable only to its authorized parent and job."""

from datetime import timedelta

import pytest
from mcp_dispatch_pg import Holder

from precis import jobrun, tool_ledger
from precis.content import bind, gate, side
from precis.content.activity import read_log
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR, attention_reads, register_type, registry_rows
from precis.users import hash_password

pytestmark = pytest.mark.db
job_store_connection = fixtures.job_store_connection


def test_read_log_is_owner_filtered_and_binds_an_exact_record(
    store, job_store_connection, monkeypatch
):
    conn = job_store_connection
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory,todo,alert")
    monkeypatch.setattr("precis.content._configured_embedder", lambda _: None)
    store.create_web_user(login="reader", abbrev="rdr", password=hash_password("test"))
    if "gripe" not in registry_rows(conn):
        register_type(conn, type="gripe", code="gr")
    content = bind(conn, actor=ACTOR)
    task = content.put("todo", title="Review", text="Work", tags=["STATUS:open"])
    content.edit(task.id, text="Revision")
    comment = content.put("todo_comment", text="Reply", under=task.id)
    other = content.put("todo", title="Private", text="Private", owner="user:other")
    hidden = content.put(
        "todo_comment", text="Private", under=task.id, owner="user:other"
    )
    old = content.put("gripe", title="Legacy issue", text="Report")
    private = content.put("gripe", title="Private", text="Report", owner="user:other")
    side.event(conn, old.id, "review", {"text": "Private event text"}, actor=ACTOR)
    number, _ = jobrun.put(
        conn,
        "llm_task",
        "job_inproc",
        ACTOR,
        thing=True,
        parent=task.id,
        params={"prompt": "The original question"},
    )
    holder = Holder("maple", "local-model", "one")
    assert jobrun.take(conn, number, holder, timedelta(minutes=2))
    jobrun.result(
        conn,
        number,
        holder,
        "job_result",
        ACTOR,
        title="Model answer",
        text="An answer",
    )
    assert jobrun.finish(conn, number, holder, "succeeded")
    conn.commit()
    tool_ledger.record_call(
        store,
        tool_ledger.ToolCallRecord(
            verb="get",
            kind="gripe",
            input_keys=["id"],
            outcome="ok",
            arg_sample=tool_ledger.arg_sample({"id": old.handle}),
            client="Example client",
        ),
    )
    overview = read_log(store, "reader")
    assert {e.handle for e in overview.entries} == {old.handle, task.handle}
    assert "The original question" not in repr(overview) and "An answer" not in repr(
        overview
    )
    log = read_log(store, "reader", handle=task.handle)
    assert log.title == task.title
    assert {e.handle for e in log.entries} == {task.handle}
    assert [e.at for e in log.entries] == sorted(
        (e.at for e in log.entries), reverse=True
    )
    assert any(e.action == "Edited" for e in log.entries)
    assert comment.handle in repr(log) and hidden.handle not in repr(log)
    assert any(
        e.attempt
        and e.attempt.prompt == "The original question"
        and e.attempt.answer == "An answer"
        for e in log.entries
    )
    issue = read_log(store, "reader", handle=old.handle)
    assert any(
        e.actor == "Example client" and "gripe/get" in e.action for e in issue.entries
    )
    assert "Private" not in repr((issue, log, overview))
    assert "The original question" not in repr(issue)
    for bad in (
        other.handle,
        private.handle,
        "gr" + str(task.id),
        comment.handle,
        "td0",
        "me1",
    ):
        with pytest.raises(LookupError):
            read_log(store, "reader", handle=bad)
    with gate.credential(lambda _kind, _number: True), pytest.raises(LookupError):
        read_log(store, "reader", handle=task.handle)
    with pytest.raises(LookupError):
        read_log(store, "unknown")
    assert attention_reads(conn, task.id) == 0
    monkeypatch.setenv("PRECIS_CORE_KINDS", "memory")
    with pytest.raises(LookupError):
        read_log(store, "reader")
