"""Replay only synthetic worker CLI replies. No subprocess, provider or database."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from precis.flow import checks, rules, steps, transcript, vendors, verification
from precis.flow.archetypes import TEMPLATES
from precis.flow.brief import SESSION, Todo
from precis.flow.coding import CODING
from precis.flow.execution import IO
from precis.flow.host import Ran
from precis.flow.runners import Inputs
from precis.load.availability import Pick
from precis.workers import task_log
from precis.workers.task_log import Exchange, Message

NOW = datetime(2026, 1, 1, tzinfo=UTC)
ANSWER = '{"outcome":"OK","summary":"ready"}'


def _stream(*events: dict[str, Any]) -> str:
    return "\n".join(json.dumps(event) for event in events)


def _codex() -> str:
    command = {"id": "a", "type": "command_execution", "command": "ls"}
    return _stream(
        {"type": "thread.started", "thread_id": "test"},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "PRIVATE"}},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "analysis", "text": "PRIVATE"},
        },
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "phase": "commentary",
                "text": "Checking",
            },
        },
        {"type": "item.started", "item": command},
        {
            "type": "item.completed",
            "item": {**command, "aggregated_output": "one", "stderr": "PRIVATE"},
        },
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "get",
                "arguments": {"id": "me1"},
                "result": {
                    "content": [
                        {"type": "text", "text": "note"},
                        {"type": "image", "data": "PRIVATE"},
                    ],
                    "_meta": "PRIVATE",
                },
            },
        },
        {
            "type": "item.completed",
            "thread_id": "other",
            "item": {"type": "agent_message", "text": "PRIVATE"},
        },
        {"type": "item.completed", "item": {"type": "agent_message", "text": ANSWER}},
        {"type": "turn.completed", "usage": "PRIVATE"},
    )


def _claude() -> str:
    def message(role: str, *blocks: dict[str, Any]) -> dict[str, Any]:
        return {"type": role, "message": {"role": role, "content": blocks}}

    text = {"type": "text", "text": "PRIVATE"}
    return _stream(
        {"type": "system", "session_id": "test", "content": "PRIVATE"},
        {"type": "result", "result": "PRIVATE interim"},
        {**message("assistant", text), "parent_tool_use_id": "other"},
        {**message("assistant", text), "session_id": "other"},
        {**message("assistant", text), "is_sidechain": True},
        {**message("assistant", text), "is_synthetic": True},
        {**message("assistant", text), "is_parent": False},
        {"type": "assistant", "message": {"content": [text], "is_sidechain": True}},
        message(
            "assistant",
            {"type": "thinking", "thinking": "PRIVATE"},
            {
                "type": "tool_use",
                "name": "Read",
                "id": "a",
                "input": {"file_path": "one"},
            },
        ),
        message(
            "user",
            text,
            {"type": "tool_result", "tool_use_id": "b", "content": "PRIVATE"},
            {
                "type": "tool_result",
                "tool_use_id": "a",
                "content": [
                    {"type": "text", "text": "body"},
                    {"type": "thinking", "thinking": "PRIVATE"},
                ],
            },
        ),
        message("assistant", {"type": "text", "text": ANSWER}),
        {"type": "result", "result": ANSWER, "usage": "PRIVATE"},
        {"type": "result", "parent_tool_use_id": "subtask", "result": "PRIVATE"},
    )


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("legacy", [True, False])
def test_worker_session(
    monkeypatch: pytest.MonkeyPatch, linked: bool, legacy: bool
) -> None:
    provider = "claude" if legacy else "codex"
    pick = Pick("key", provider, "chosen", "high", "vendor", "exec")
    ctx: Any = SimpleNamespace(is_cancel_requested=lambda: False)
    saved: list[Exchange] = []
    seen: list[bool] = []

    def eligible(subject: object) -> bool:
        assert subject is ctx
        seen.append(True)
        return linked

    def confined(argv: list[str], **kwargs: Any) -> Ran:
        assert seen == [True]
        assert kwargs["writable"] == legacy
        assert "Task details" in kwargs["stdin"]
        assert "PRIVATE comment" in kwargs["stdin"]
        if legacy:
            assert SESSION in kwargs["stdin"]
            expected = vendors.session_argv("claude", "chosen", "high", writable=True)
            if linked:
                pos = expected.index("--output-format") + 1
                expected[pos : pos + 1] = ["stream-json", "--verbose"]
            out = _claude() if linked else json.dumps({"result": ANSWER})
        else:
            assert "PRIVATE model instructions" in kwargs["stdin"]
            expected = verification.command(pick, writable=False)
            if linked:
                expected.insert(-1, "--json")
            out = _codex() if linked else ANSWER
        assert argv == expected
        return Ran(0, out, "PRIVATE CLI diagnostics")

    monkeypatch.setattr(task_log, "eligible", eligible)
    monkeypatch.setattr(
        task_log, "save", lambda subject, exchange: saved.append(exchange)
    )
    host: Any = SimpleNamespace(
        confined=confined, workdir=lambda name: Path("."), remove=lambda path: None
    )
    if legacy:
        work = steps.Work(
            host,
            checks.Commands(),
            "remote",
            CODING["300"],
            replace(
                rules.start(7, "coding", "base", NOW.isoformat()),
                plan={"approach": "Prior task", "metadata": "PRIVATE"},
                receipt={"files": ["calc.py"], "stderr": "PRIVATE"},
                report="PRIVATE",
            ),
            Todo(7, "Task details", ("PRIVATE comment",)),
            pick,
            1,
            0,
            NOW,
            lambda: True,
            ctx,
        )
        answer = steps.CodeStep.ask(work, Path("."))
    else:
        io = IO(
            ctx,
            SimpleNamespace(id=1),
            TEMPLATES["coding"][100],
            time.monotonic() + 300,
            "td7\nTask details\nPRIVATE comment",
            host,
            pick,
            "PRIVATE model instructions",
            {"flow_account": "PRIVATE"},
            task_text="Task details",
        )
        inputs = Inputs(
            io.step.skill_or_fn,
            {"summary": "Prior task", "model_note_rev": "PRIVATE"},
            {},
        )
        answer = io.session(inputs, writable=False, review=False).answer
    assert answer == json.loads(ANSWER)
    if not linked:
        assert saved == []
        return
    assert len(saved) == 1 and saved[0].model == pick.model
    first, *rest = saved[0].messages
    assert first.role == "input" and "Task details" in first.text
    assert all("PRIVATE" not in msg.text for msg in saved[0].messages)
    if legacy:
        assert first.text == "Task details"
        assert rest == [
            Message("tool_call", '{"file_path": "one"}', "Read"),
            Message("tool_result", "body", "Read"),
            Message("output", ANSWER),
        ]
    else:
        assert "Prior task" in first.text
        assert rest == [
            Message("output", "Checking"),
            Message("tool_call", "ls", "command_execution"),
            Message("tool_result", "one", "command_execution"),
            Message("tool_call", '{"id": "me1"}', "get"),
            Message("tool_result", "note", "get"),
            Message("output", ANSWER),
        ]


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_no_stream_fallback_or_error_echo(
    monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    pick = Pick("key", provider, "chosen", None, "vendor", "exec")
    ctx: Any = object()
    monkeypatch.setattr(task_log, "eligible", lambda _: True)
    monkeypatch.setattr(task_log, "save", lambda *_: None)
    argv = verification.command(pick, writable=True)
    assert transcript.start(None, pick, argv, lambda: pytest.fail("unlinked")) is None
    assert argv == verification.command(pick, writable=True)
    capture = transcript.start(ctx, pick, argv, lambda: "task")
    assert capture
    raw = ANSWER + '\n{"type":"error","message":"PRIVATE"}'
    for ran in (Ran(0, raw, ""), Ran(1, raw, "PRIVATE")):
        reply = capture.reply(ran, NOW)
        assert reply.text is None and reply.error == "vendor error"
    reply = capture.reply(Ran(1, raw, "429 PRIVATE"), NOW)
    assert reply.text is None and reply.error == "quota" and reply.retry_at


@pytest.mark.parametrize(
    "detail", [{"result": "429 PRIVATE"}, {"errors": ["quota PRIVATE"]}]
)
def test_last_parent_result_overrides_interim_success(
    monkeypatch: pytest.MonkeyPatch,
    detail: dict[str, Any],
) -> None:
    pick = Pick("key", "claude", "chosen", None, "vendor", "exec")
    ctx: Any = object()
    saved: list[Exchange] = []
    monkeypatch.setattr(task_log, "eligible", lambda _: True)
    monkeypatch.setattr(task_log, "save", lambda _, exchange: saved.append(exchange))
    capture = transcript.start(
        ctx, pick, verification.command(pick, writable=False), lambda: "task"
    )
    assert capture
    out = _stream(
        {"type": "result", "result": ANSWER},
        {"type": "result", "is_error": True, **detail},
        {"type": "result", "result": ANSWER, "is_sidechain": True},
        {"type": "result", "result": ANSWER, "is_synthetic": True},
    )
    reply = capture.reply(Ran(0, out, ""), NOW)
    assert reply.text is None and reply.error == "quota" and reply.retry_at
    assert saved == [Exchange("chosen", (Message("input", "task"),))]


@pytest.mark.parametrize("linked", [True, False])
def test_optional_projection_never_changes_execution(
    monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    pick = Pick("key", "claude", "chosen", None, "vendor", "exec")
    ctx: Any = object()
    monkeypatch.setattr(task_log, "eligible", lambda _: linked)
    monkeypatch.setattr(task_log, "save", lambda *_: pytest.fail("no log expected"))

    def malformed() -> str:
        assert linked
        raise TypeError("bad projection")

    def confined(argv: list[str], **kwargs: Any) -> Ran:
        assert argv == verification.command(pick, writable=False)
        assert kwargs["stdin"] == "full prompt"
        return Ran(0, json.dumps({"result": ANSWER}), "")

    host: Any = SimpleNamespace(confined=confined)
    assert verification.ask(
        host, Path("."), pick, "full prompt", {"OK"}, ctx=ctx, task_input=malformed
    ) == json.loads(ANSWER)
