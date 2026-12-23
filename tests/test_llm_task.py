"""Short prompts use the shared service, admission and completion paths."""

import io
from unittest.mock import Mock

import httpx
import pytest
from mcp_dispatch_pg import Content

from precis import jobrun
from precis.cli import _build_parser
from precis.cli import llm_task as command
from precis.errors import BadInput
from precis.workers import (
    capability_probe,
    job_types,
    llm_task,
    registry,
    services,
    task_log,
)
from precis.workers.executors import job_inproc
from tests import test_unified_worker_admission as cases

node = cases.node
job_store_connection = cases.job_store_connection


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "llm_task")
    monkeypatch.setenv("PRECIS_LLM_TASK_MODEL", "tiny")
    monkeypatch.setenv("PRECIS_LLM_TASK_PORT", "8123")
    monkeypatch.delenv("PRECIS_LLM_TASK_DISABLE_THINKING", raising=False)
    monkeypatch.delenv("PRECIS_INCLUDE_JOB_TYPES", raising=False)
    monkeypatch.delenv("PRECIS_SUSPENDED_JOB_TYPES", raising=False)


def _response(body):
    return httpx.Response(
        200, json=body, request=httpx.Request("GET", "http://localhost")
    )


def _reply(text="42", reason="stop"):
    return _response(
        {"choices": [{"message": {"content": text}, "finish_reason": reason}]}
    )


def test_installed_service_probes_only_the_assigned_model(configured, monkeypatch):
    spec = job_types.get_job_type("llm_task")
    assert spec and spec.service
    assert spec.service.placement == spec.service.requires == {"llm_task"}
    selection = services.selected()
    assert selection and selection.passes == {"heartbeat", "job_inproc"}
    fetch = Mock(return_value=_response({"data": [{"id": "tiny"}]}))
    monkeypatch.setattr(httpx, "get", fetch)
    probe = capability_probe.probe_host_resources
    assert probe()["llm_task"] == 1
    fetch.assert_called_once_with(
        "http://127.0.0.1:8123/v1/models", timeout=2, trust_env=False
    )
    fetch.return_value = _response({"data": [{"id": "another"}]})
    assert probe()["llm_task"] == 0
    fetch.side_effect = httpx.ConnectError("offline")
    assert probe()["llm_task"] == 0
    fetch.reset_mock()
    monkeypatch.setenv("PRECIS_SUSPENDED_JOB_TYPES", "llm_task")
    assert probe()["llm_task"] == 0
    monkeypatch.setenv("PRECIS_WORKER_SERVICES", "")
    assert probe()["llm_task"] == 0
    fetch.assert_not_called()


@pytest.mark.parametrize("port", ["", "65536", "0", "8000/elsewhere", "80@remote"])
def test_worker_preflight_requires_a_local_port(configured, monkeypatch, port):
    monkeypatch.setenv("PRECIS_LLM_TASK_PORT", port)
    monkeypatch.setenv("PRECIS_NODE", "maple")
    monkeypatch.setenv("PRECIS_HOST_NAME", "maple")
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    selection = services.selected()
    assert selection
    with pytest.raises(ValueError, match="PRECIS_LLM_TASK_PORT"):
        services.validate(selection.passes, selection)


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"prompt": "  "},
        {"prompt": "x" * 8193},
        {"prompt": "x\x00y"},
        {"prompt": "x", "max_tokens": True},
        {"prompt": "x", "max_tokens": 1025},
    ],
)
def test_bad_prompt_refused_before_queue(params):
    validate = llm_task.spec().refuse_params
    assert validate
    with pytest.raises(BadInput):
        validate(params)


@pytest.mark.parametrize(
    "reply",
    [
        _reply(""),
        _reply("<think>private</think>"),
        _reply("partial", "length"),
        _response({}),
        httpx.ReadTimeout("private"),
    ],
)
def test_unusable_answer_cannot_succeed(configured, monkeypatch, reply):
    send = Mock(side_effect=[reply])
    monkeypatch.setattr(httpx, "post", send)
    ctx = Mock(meta={"params": {"prompt": "private"}})
    ctx.is_cancel_requested.return_value = False
    spec = llm_task.spec()
    assert spec.dispatch
    spec.dispatch(ctx, spec)
    ctx.record_failure.assert_called_once()
    assert "private" not in repr(ctx.record_failure.call_args)
    ctx.result.assert_not_called()


def test_short_template_setting_and_exhausted_budget(configured, monkeypatch):
    monkeypatch.setenv("PRECIS_LLM_TASK_DISABLE_THINKING", "1")
    send = Mock(return_value=_reply(None, "length"))
    monkeypatch.setattr(httpx, "post", send)
    ctx = Mock(meta={"params": {"prompt": "sum", "max_tokens": 200}})
    ctx.is_cancel_requested.return_value = False
    spec = llm_task.spec()
    assert spec.dispatch
    spec.dispatch(ctx, spec)
    payload = send.call_args.kwargs["json"]
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert "token limit reached (200)" in ctx.record_failure.call_args.args[0]
    ctx.result.assert_not_called()


def test_cancel_during_inference_discards_answer(configured, monkeypatch):
    monkeypatch.setattr(httpx, "post", Mock(return_value=_reply()))
    save = Mock()
    monkeypatch.setattr(task_log, "eligible", lambda ctx: True)
    monkeypatch.setattr(task_log, "save", save)
    ctx = Mock(meta={"params": {"prompt": "sum"}})
    ctx.is_cancel_requested.side_effect = [False, True]
    spec = llm_task.spec()
    assert spec.dispatch
    spec.dispatch(ctx, spec)
    ctx.set_status.assert_called_once_with("cancelled")
    ctx.result.assert_not_called()
    save.assert_not_called()


@pytest.mark.parametrize("reason", ["length", "tool_calls"])
def test_incomplete_capture_is_visible_text_and_calls_only(
    configured, monkeypatch, reason
):
    message = {
        "content": "full visible partial answer",
        "reasoning_content": "private reasoning",
        "tool_calls": [{"function": {"name": "inspect", "arguments": '{"n": 2}'}}],
    }
    send = Mock(
        return_value=_response(
            {"choices": [{"message": message, "finish_reason": reason}]}
        )
    )
    monkeypatch.setattr(httpx, "post", send)
    monkeypatch.setattr(task_log, "eligible", lambda ctx: True)
    save = Mock()
    monkeypatch.setattr(task_log, "save", save)
    ctx = Mock(meta={"params": {"prompt": "original question"}})
    ctx.is_cancel_requested.return_value = False
    spec = llm_task.spec()
    assert spec.dispatch
    spec.dispatch(ctx, spec)
    send.assert_called_once()
    save.assert_called_once_with(
        ctx,
        task_log.Exchange(
            "tiny",
            (
                task_log.Message("input", "original question"),
                task_log.Message("output", "full visible partial answer"),
                task_log.Message("tool_call", '{"n": 2}', "inspect"),
            ),
        ),
    )
    ctx.record_failure.assert_called_once()
    ctx.result.assert_not_called()
    assert "partial answer" not in repr(ctx.record_failure.call_args)


def test_result_removes_thinking_and_small_secrets_even_without_capture(
    configured, monkeypatch
):
    reply = _reply("<think>private reasoning</think>Answer: token=private-key")
    monkeypatch.setattr(httpx, "post", Mock(return_value=reply))
    model, answer = llm_task._complete("original question", 50)
    assert model == "tiny" and "Answer:" in answer and "private" not in answer


def test_client_refuses_an_unavailable_pin_and_routes_without_one(monkeypatch):
    parser = _build_parser(("llm-task",))
    runtime = Mock()
    runtime.dispatch_with_status.return_value = ("queued", False)
    monkeypatch.setattr("precis.runtime.build_runtime", lambda **kwargs: runtime)
    monkeypatch.setenv("PRECIS_JOB_RUN", "1")
    monkeypatch.setattr("sys.stdin", io.StringIO("short question"))
    monkeypatch.setattr(
        command,
        "_workers",
        lambda store: [
            {"host": "maple", "offered": False},
            {"host": "ash", "offered": True, "free": 0},
        ],
    )
    start = ["llm-task", "submit", "td42", "--key", "sample"]
    with pytest.raises(SystemExit, match="No eligible"):
        command.run(parser.parse_args([*start, "--host", "maple"]))
    runtime.dispatch_with_status.assert_not_called()
    command.run(parser.parse_args(start))
    runtime.dispatch_with_status.assert_called_once_with(
        "put",
        {
            "kind": "job",
            "job_type": "llm_task",
            "parent_id": "42",
            "params": {"prompt": "short question"},
            "idem_key": "llm_task:42:sample",
        },
    )
    command.run(parser.parse_args(["llm-task", "get", "jo21"]))
    runtime.dispatch_with_status.assert_called_with(
        "get", {"kind": "job", "id": "jo21", "view": "result"}
    )


@pytest.mark.db
def test_worker_waits_for_its_own_model_then_refunds_and_finishes(
    node, store, configured, monkeypatch
):
    conn, holder = node
    spec = llm_task.spec()
    monkeypatch.setenv("PRECIS_NODE", holder.host)
    monkeypatch.setitem(job_types._PLUGIN_SPECS, spec.name, spec)
    monkeypatch.setitem(registry.SERVICES_BY_NAME, spec.name, spec.service)
    send = Mock(return_value=_reply())
    monkeypatch.setattr(httpx, "post", send)
    task = Content(conn, actor="writer").put("todo", text="Review answer")
    run, _ = jobrun.put(
        conn,
        spec.name,
        "job_inproc",
        "writer",
        thing=True,
        parent=task.id,
        title="Arithmetic",
        params={"prompt": "six times seven", "max_tokens": 80},
    )
    conn.commit()
    assert job_inproc.run_job_inproc_pass(store)["claimed"] == 0
    send.assert_not_called()
    store.sync_host_resource_slots(holder.host, {**cases.CAP, "llm_task": 1})
    assert job_inproc.run_job_inproc_pass(store) == {"claimed": 1, "ok": 1, "failed": 0}
    result = jobrun.get(conn, run)
    assert result and result.state == "succeeded"
    assert task_log.read(result) == (
        task_log.Exchange(
            "tiny",
            (
                task_log.Message("input", "six times seven"),
                task_log.Message("output", "42"),
            ),
        ),
    )
    assert not cases._holds(conn, run)
    assert cases.gates._free(conn, "llm_task") == 1
    assert job_inproc.run_job_inproc_pass(store)["claimed"] == 0
    send.assert_called_once_with(
        "http://127.0.0.1:8123/v1/chat/completions",
        json={
            "model": "tiny",
            "temperature": 0,
            "max_tokens": 80,
            "messages": [{"role": "user", "content": "six times seven"}],
        },
        timeout=httpx.Timeout(90, connect=3),
        trust_env=False,
    )
