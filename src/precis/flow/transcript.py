"""Visible exchanges for one task-linked flow subprocess, never a session history."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis.flow import vendors
from precis.workers import task_log
from precis.workers.task_log import Exchange, Message

if TYPE_CHECKING:
    from datetime import datetime

    from precis_load.availability import Pick

    from precis.flow.host import Ran
    from precis.workers.executors._context import DispatchContext

QUOTA = re.compile(r"\b429\b|quota|rate.?limit|usage limit", re.I)
Event = dict[str, Any]


def start(
    ctx: DispatchContext | None,
    pick: Pick,
    argv: list[str],
    task_input: Callable[[], str] | None,
) -> Capture | None:
    """Select a stream only for a claimed task and a known CLI invocation."""
    if ctx is None or task_input is None or not task_log.eligible(ctx):
        return None
    try:
        task = task_input()
    except (
        AttributeError,
        LookupError,
        TypeError,
        ValueError,
        OverflowError,
        RuntimeError,
    ):
        # A malformed optional projection must leave the normal CLI intact.
        return None
    if not isinstance(task, str):
        return None
    if pick.provider == "claude" and "--output-format" in argv:
        pos = argv.index("--output-format") + 1
        argv[pos : pos + 1] = ["stream-json", "--verbose"]
    elif pick.provider == "codex" and argv[-1:] == ["-"]:
        argv.insert(-1, "--json")
    else:
        return None
    return Capture(ctx, pick, task)


@dataclass(frozen=True, slots=True, repr=False)
class Capture:
    ctx: DispatchContext
    pick: Pick
    task: str

    def reply(self, ran: Ran, now: datetime) -> vendors.Reply:
        if ran.stopped:
            return vendors._failure("timeout", now)
        messages = [Message("input", self.task)]
        parse = _claude if self.pick.provider == "claude" else _codex
        reply = parse(ran, now, messages)
        task_log.save(self.ctx, Exchange(self.pick.model, tuple(messages)))
        return reply


def _secondary(event: Event) -> bool:
    return event.get("is_parent") is False or any(
        event.get(key)
        for key in (
            "parent_tool_use_id",
            "parentToolUseId",
            "isSidechain",
            "is_sidechain",
            "isSynthetic",
            "is_synthetic",
        )
    )


def _events(stdout: str, identity: str) -> Iterator[Event]:
    session = None
    for line in stdout.split("\n"):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or _secondary(event):
            continue
        inner = event.get("message") if identity == "session_id" else event.get("item")
        if isinstance(inner, dict) and _secondary(inner):
            continue
        if isinstance(key := event.get(identity), str):
            if session is not None and key != session:
                # Codex item events need not repeat the thread id. Do not
                # accept unlabelled items after a different thread begins.
                if event.get("type") == "thread.started":
                    break
                continue
            session = key
        yield event


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            part["text"]
            for part in value
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
    return ""


def _failure(ran: Ran, now: datetime, detail: object) -> vendors.Reply:
    # Preserve quota deferrals without exposing stderr, errors or stream tails.
    quota = QUOTA.search(ran.err) or (isinstance(detail, str) and QUOTA.search(detail))
    return vendors._failure("quota" if quota else "vendor error", now)


def _claude(ran: Ran, now: datetime, messages: list[Message]) -> vendors.Reply:
    tools: dict[str, str] = {}
    last: Event = {}
    for event in _events(ran.out, "session_id"):
        kind = event.get("type")
        if kind == "result":
            # Claude can emit interim results before the authoritative one.
            last = event
            continue
        message = event.get("message")
        if (
            kind not in ("assistant", "user")
            or not isinstance(message, dict)
            or event.get("error")
            or message.get("model") == "<synthetic>"
        ):
            continue
        blocks = message.get("content")
        if message.get("role", kind) != kind or not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if kind == "user":
                key = block.get("tool_use_id")
                if (
                    block.get("type") == "tool_result"
                    and isinstance(key, str)
                    and key in tools
                ):
                    messages.append(
                        Message(
                            "tool_result", _text(block.get("content")), tools.pop(key)
                        )
                    )
            elif block.get("type") == "text" and isinstance(block.get("text"), str):
                messages.append(Message("output", block["text"]))
            elif block.get("type") == "tool_use":
                key, name, args = block.get("id"), block.get("name"), block.get("input")
                if (
                    isinstance(key, str)
                    and isinstance(name, str)
                    and isinstance(args, dict)
                ):
                    tools[key] = name
                    messages.append(
                        Message("tool_call", json.dumps(args, ensure_ascii=False), name)
                    )
    result = last.get("result")
    if (
        ran.rc != 0
        or last.get("is_error")
        or last.get("subtype", "success") != "success"
        or not isinstance(result, str)
        or not result
    ):
        errors = last.get("errors")
        if isinstance(errors, list) and any(
            isinstance(error, str) and QUOTA.search(error) for error in errors
        ):
            return _failure(ran, now, "quota")
        return _failure(ran, now, result)
    final = Message("output", result)
    if messages[-1] != final:
        messages.append(final)
    return vendors.Reply(result)


def _codex_tool(item: Event) -> tuple[str, str, str] | None:
    kind = item.get("type")
    if kind == "command_execution" and isinstance(item.get("command"), str):
        # aggregated_output is the tool result shown to the model. The CLI's
        # own stderr and diagnostic events are never part of an exchange.
        return kind, item["command"], _text(item.get("aggregated_output"))
    if kind == "mcp_tool_call" and isinstance(item.get("tool"), str):
        result = item.get("result")
        content = result.get("content") if isinstance(result, dict) else None
        args = item.get("arguments")
        if isinstance(args, dict):
            return item["tool"], json.dumps(args, ensure_ascii=False), _text(content)
    return None


def _codex(ran: Ran, now: datetime, messages: list[Message]) -> vendors.Reply:
    final = ""
    detail = None
    started: set[str] = set()
    for event in _events(ran.out, "thread_id"):
        kind = event.get("type")
        if kind == "turn.completed":
            if ran.rc == 0 and final:
                return vendors.Reply(final)
            break
        if kind == "turn.failed":
            error = event.get("error")
            if isinstance(error, dict):
                detail = error.get("message", detail)
            break
        if kind == "error":
            detail = event.get("message")
        item = event.get("item")
        if kind not in ("item.started", "item.completed") or not isinstance(item, dict):
            continue
        if item.get("type") == "agent_message" and kind == "item.completed":
            phase = item.get("phase")
            if phase in (None, "commentary", "final_answer") and isinstance(
                item.get("text"), str
            ):
                final = item["text"].strip() if phase != "commentary" else ""
                messages.append(Message("output", item["text"]))
        elif tool := _codex_tool(item):
            name, args, result = tool
            key = item.get("id")
            if not isinstance(key, str) or key not in started:
                messages.append(Message("tool_call", args, name))
            if kind == "item.completed":
                messages.append(Message("tool_result", result, name))
            elif isinstance(key, str):
                started.add(key)
    return _failure(ran, now, detail)
