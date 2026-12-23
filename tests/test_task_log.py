"""Private execution trace checks on the real worker claim and disposable queue."""

import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import Mock

import pytest
from mcp_dispatch_pg import Content, Holder

from precis import jobrun
from precis.testing import jobrun as fixtures
from precis.testing.content import ACTOR, register_type, registry_rows
from precis.workers import claim_holds, task_log
from precis.workers.executors._context import DispatchContext
from precis.workers.task_log import Exchange, Message

job_store_connection = fixtures.job_store_connection
_HOLDER = Holder("maple", "local-model", "one")
_LEASE = timedelta(minutes=3)
_SAMPLE = Exchange("tiny", (Message("input", "question"), Message("output", "answer")))


def _get(conn, number: int) -> jobrun.Run:
    run = jobrun.get(conn, number)
    assert run is not None
    return run


def _take(store, conn, number):
    run = jobrun.take(conn, number, _HOLDER, _LEASE)
    assert run
    conn.commit()
    return DispatchContext(
        store=store,
        ref_id=number,
        title="Example",
        meta=claim_holds.metadata(run),
        set_status=Mock(),
        append_chunk=Mock(),
        set_meta=Mock(),
        record_failure=Mock(),
        is_cancel_requested=Mock(return_value=False),
        result=Mock(),
    )


def _start(store, conn, kind, parent):
    number, _ = jobrun.put(
        conn,
        kind,
        "job_inproc",
        ACTOR,
        parent=parent,
        thing=kind == "llm_task",
        params={"prompt": "question"},
        data={"keep": True},
    )
    return _take(store, conn, number)


@pytest.mark.parametrize(
    "line",
    [
        "Received: password" + "=small-value",
        "printf --token=small-value",
        "cmd --password plain-small-value",
        "export MY_PRIVATE_KEY='small-value more'",
        "env CLOUD_ACCESS_TOKEN=small-value",
        "Authorization: Basic small-value",
        "Bearer small-value",
        "Cookie: user=a; sid=small-value",
        "Set-Cookie: session=small-value; Path=/",
        "https://reader:" + "small-value" + "@example.invalid/a?key" + "=small-value",
        "<think>small-value</think>public",
        "public<thinking>small-value",
        "small-value</think>public",
    ],
)
def test_plain_mask(line):
    assert "small-value" not in task_log.mask(line)


def test_mask_json_nested_fields_and_private_reasoning():
    plain = '{ "max_tokens": 25, "tool": "notes", "safe": [true, "one"] }'
    assert task_log.mask(plain) == plain
    source = {
        "headers": {"X-Foo": "private"},
        "env": {"OTHER": "private"},
        "args": [{"name": "TOKEN", "value": "private"}, {"token": "private"}],
        "arguments": json.dumps({"auth": "private", "clientSecret": "private"}),
        "reasoning_content": "private",
        "output": [
            {"type": "thinking", "text": "private"},
            {"type": "text", "text": "visible"},
        ],
    }
    text = task_log.mask(json.dumps(source))
    assert "private" not in text and "reasoning_content" not in text
    assert json.loads(text)["output"][1]["text"] == "visible"
    assert task_log.mask(text) == text


@pytest.mark.db
def test_unattributed_search_and_sensitive_reads_store_no_result(
    store, job_store_connection
):
    conn = job_store_connection
    content = Content(conn, actor=ACTOR)
    parent = content.put("todo", text="Review").id
    ctx = _start(store, conn, "llm_ro", parent)
    calls = (
        ("Read", '{"file_path":"/etc/precis/flow/mcp.token"}'),
        ("command_execution", "printenv"),
        ("Bash", '{"command":"cat .env"}'),
        ("mcp__precis__search", '{"path":"memory/search","q":"work"}'),
        ("get", '{"id":["me1", "me2"]}'),
    )
    for name, args in calls:
        task_log.save(
            ctx,
            Exchange(
                "demo",
                (
                    Message("tool_call", args, name),
                    Message("tool_result", "unlabelled private result", name),
                ),
            ),
        )
    row = _get(conn, ctx.ref_id)
    assert "unlabelled private result" not in json.dumps(row.data)
    turns = task_log.read(row)
    assert len(turns) == len(calls)
    assert all(t.messages[-1].text == "[Tool result withheld]" for t in turns)


@pytest.mark.db
@pytest.mark.parametrize(
    ("kind", "parent_type"),
    [("llm_task", "todo"), ("llm_ro", "todo"), ("llm_code", "gripe")],
)
def test_capture_append_and_identity(store, job_store_connection, kind, parent_type):
    conn = job_store_connection
    if parent_type == "gripe" and "gripe" not in registry_rows(conn):
        register_type(conn, type="gripe", code="gr")
    content = Content(conn, actor=ACTOR)
    parent = content.put(parent_type, text="Review", tags=["gripe"]).id
    ctx = _start(store, conn, kind, parent)
    assert task_log.eligible(ctx)
    task_log.save(ctx, _SAMPLE)
    task_log.save(
        ctx,
        Exchange(
            "token=private",
            (
                Message(
                    "tool_call", '{"key":"private","value":"public"}', "Bearer private"
                ),
                Message("tool_result", "headers: private"),
                Message("output", "<think>private</think>" + "visible " * 2000),
            ),
        ),
    )
    run = jobrun.get(conn, ctx.ref_id)
    assert run and run.data["keep"] and run.params == {"prompt": "question"}
    assert "private" not in json.dumps(run.data)
    first, second = task_log.read(run)
    assert first == _SAMPLE
    assert second.messages[-1].text == "visible " * 2000
    assert "public" in second.messages[0].text
    for changes in (
        {"id": run.id + 1},
        {"parent": parent + 1},
        {"claim_generation": 2},
        {"job_type": "compute"},
        {"state": "cancelled"},
    ):
        assert not task_log.read(replace(run, **changes))
    raw = run.data["task_log"]["exchanges"][0]["messages"][0]
    raw["text"] = "password=private"
    assert "private" not in task_log.read(run)[0].messages[0].text
    raw["role"] = "reasoning"
    assert not task_log.read(run)


@pytest.mark.db
def test_reclaim_retry_and_late_cancel(store, job_store_connection):
    conn = job_store_connection
    parent = Content(conn, actor=ACTOR).put("todo", text="Review").id
    ctx = _start(store, conn, "llm_task", parent)
    task_log.save(ctx, _SAMPLE)
    old = jobrun.get(conn, ctx.ref_id)
    assert old and task_log.read(old) == (_SAMPLE,)
    assert jobrun.yield_run(conn, old.id, old.claim)
    renewed = _take(store, conn, old.id)
    assert not task_log.eligible(ctx)
    task_log.save(ctx, _SAMPLE)
    current = jobrun.get(conn, old.id)
    assert current and not task_log.read(current)
    task_log.save(renewed, Exchange("new", _SAMPLE.messages))
    current = _get(conn, old.id)
    assert [item.model for item in task_log.read(current)] == ["new"]
    assert jobrun.finish(conn, current.id, current.claim, "failed")
    retry = _take(store, conn, jobrun.retry(conn, current.id, ACTOR))
    assert task_log.eligible(retry)
    assert not task_log.read(_get(conn, retry.ref_id))
    assert jobrun.cancel(conn, retry.ref_id) == "cancel_requested"
    conn.commit()
    task_log.save(retry, _SAMPLE)
    assert not task_log.eligible(retry)
    assert "task_log" not in (_get(conn, retry.ref_id).data or {})


@pytest.mark.db
def test_capture_skips_unrelated_unclaimed_and_retired_tasks(
    store, job_store_connection
):
    conn = job_store_connection
    content = Content(conn, actor=ACTOR)
    task = content.put("todo", text="Review")
    memory = content.put("memory", text="Unrelated")
    comment = content.put("todo_comment", text="Reply", under=task.id)
    held = _start(store, conn, "llm_task", task.id)
    fake = replace(held, meta=dict(held.meta))
    assert task_log.eligible(held)
    assert not task_log.eligible(fake)
    task_log.save(fake, _SAMPLE)
    assert "task_log" not in _get(conn, held.ref_id).data
    for kind, parent in (
        ("compute", task.id),
        ("llm_ro", memory.id),
        ("llm_task", None),
        ("llm_task", comment.id),
    ):
        ctx = _start(store, conn, kind, parent)
        assert not task_log.eligible(ctx)
        task_log.save(ctx, _SAMPLE)
        assert "task_log" not in _get(conn, ctx.ref_id).data
    content.retire(task.id)
    conn.commit()
    assert not task_log.eligible(held)
    task_log.save(held, _SAMPLE)
    assert "task_log" not in _get(conn, held.ref_id).data
