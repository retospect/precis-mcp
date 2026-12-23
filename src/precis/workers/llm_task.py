"""A short text completion on the claiming worker's own inference server.

Only the operator selects the loopback port and model. A separate single slot
keeps short jobs off machines that merely have historical model inventory.
Placement is mandatory even when no other machine advertises a slot.
"""

from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING, Any

import httpx

from precis.errors import BadInput
from precis.utils.hostname import host_name
from precis.workers import task_log
from precis.workers.job_types import JobTypeSpec

if TYPE_CHECKING:
    from precis.workers.executors._context import DispatchContext

NAME = "llm_task"
MAX_PROMPT = 8192
MAX_TOKENS = 1024
_PARAMS = {
    "type": "object",
    "required": ["prompt"],
    "additionalProperties": False,
    "properties": {
        "prompt": {"type": "string", "maxLength": MAX_PROMPT},
        "max_tokens": {"type": "integer", "minimum": 1, "maximum": MAX_TOKENS},
        "target_node": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9.-]*$"},
    },
}


def endpoint() -> tuple[str, str]:
    """Validate the deployment settings offline, including at worker boot."""
    model = os.environ.get("PRECIS_LLM_TASK_MODEL", "")
    port = os.environ.get("PRECIS_LLM_TASK_PORT", "")
    if not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,200}", model):
        raise ValueError("llm_task needs PRECIS_LLM_TASK_MODEL")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("llm_task needs PRECIS_LLM_TASK_PORT in 1..65535")
    return f"http://127.0.0.1:{int(port)}/v1", model


def ready() -> bool:
    """Fail closed on a down server, malformed catalogue or missing model."""
    try:
        base, model = endpoint()
        response = httpx.get(f"{base}/models", timeout=2, trust_env=False)
        response.raise_for_status()
        body = response.json()
        rows = body.get("data") if isinstance(body, dict) else None
        return isinstance(rows, list) and any(
            isinstance(row, dict) and row.get("id") == model for row in rows
        )
    except (ValueError, httpx.HTTPError):
        return False


def _validate(params: dict[str, Any]) -> None:
    prompt = params.get("prompt")
    if (
        not isinstance(prompt, str)
        or not prompt.strip()
        or "\x00" in prompt
        or len(prompt) > MAX_PROMPT
    ):
        raise BadInput(
            "llm_task needs a nonempty prompt",
            next=f"send params.prompt with 1 to {MAX_PROMPT} characters and no NUL",
        )
    tokens = params.get("max_tokens", MAX_TOKENS)
    if type(tokens) is not int or not 1 <= tokens <= MAX_TOKENS:
        raise BadInput(
            "invalid llm_task output budget",
            next=f"omit max_tokens or choose an integer from 1 to {MAX_TOKENS}",
        )


class _Incomplete(ValueError):
    """A safe diagnostic about the completion, without any model text."""


def _visible(message: dict[str, Any]) -> list[task_log.Message]:
    """Keep only user-visible text and requested calls, never provider metadata."""
    messages = []
    for field in ("content", "refusal"):
        text = message.get(field)
        if isinstance(text, str) and text:
            messages.append(task_log.Message("output", text))
    calls = message.get("tool_calls")
    for call in calls if isinstance(calls, list) else ():
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict):
            continue
        name, args = function.get("name"), function.get("arguments")
        if isinstance(args, (dict, list)):
            args = json.dumps(args, ensure_ascii=False)
        if isinstance(name, str) and isinstance(args, str):
            messages.append(task_log.Message("tool_call", args, name))
    return messages


def _complete(
    prompt: str, tokens: int, trace: list[task_log.Exchange] | None = None
) -> tuple[str, str]:
    base, model = endpoint()
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": tokens,
        "temperature": 0,
    }
    if os.environ.get("PRECIS_LLM_TASK_DISABLE_THINKING") == "1":
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    if trace is not None:
        trace.append(task_log.Exchange(model, (task_log.Message("input", prompt),)))
    response = httpx.post(
        f"{base}/chat/completions",
        json=payload,
        timeout=httpx.Timeout(90, connect=3),
        trust_env=False,
    )
    response.raise_for_status()
    choice = response.json()["choices"][0]
    if not isinstance(choice, dict):
        raise _Incomplete("malformed reply")
    if trace is not None and isinstance(choice.get("message"), dict):
        try:
            trace[0] = task_log.Exchange(
                model, (*trace[0].messages, *_visible(choice["message"]))
            )
        except (TypeError, ValueError, RecursionError):
            pass
    if choice.get("finish_reason") == "length":
        raise _Incomplete(f"token limit reached ({tokens})")
    message = choice["message"]
    if not isinstance(message, dict):
        raise _Incomplete("malformed reply")
    answer = message["content"]
    if (
        choice.get("finish_reason") != "stop"
        or message.get("tool_calls")
        or message.get("refusal")
        or not isinstance(answer, str)
        or not answer.strip()
        or len(answer) > 16384
        or "\x00" in answer
    ):
        raise _Incomplete("missing or incomplete text answer")
    visible = task_log.mask(answer.strip()).strip()
    if not visible:
        raise _Incomplete("missing text answer")
    return model, visible


def _dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
    params = ctx.meta["params"]
    _validate(params)
    if ctx.result is None:
        raise RuntimeError("llm_task requires queue result storage")
    if ctx.is_cancel_requested():
        ctx.set_status("cancelled")
        return
    trace: list[task_log.Exchange] | None = [] if task_log.eligible(ctx) else None
    failure = ""
    try:
        model, answer = _complete(
            params["prompt"], params.get("max_tokens", MAX_TOKENS), trace
        )
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
        # Never copy prompts or provider error bodies to events or worker logs.
        failure = str(exc) if isinstance(exc, _Incomplete) else type(exc).__name__
    if ctx.is_cancel_requested():
        ctx.set_status("cancelled")
        return
    if trace:
        task_log.save(ctx, trace[0])
    if failure:
        ctx.record_failure(
            f"Local inference failed on {host_name()} ({failure}). "
            "Check the model service and output budget.",
            failure_class="infra",
        )
        return
    ctx.result(
        "job_result",
        title="Model answer",
        text=answer,
        data={"model": model, "host": host_name()},
    )


def spec() -> JobTypeSpec:
    from precis.workers.registry import ServiceKind, ServiceSpec

    tokens = frozenset({NAME})
    return JobTypeSpec(
        name=NAME,
        description="One prompt and one text answer from a worker-local model.",
        params_schema=_PARAMS,
        compatible_executors=frozenset({"job_inproc"}),
        requires=frozenset(),
        refuse_params=_validate,
        dispatch=_dispatch,
        service=ServiceSpec(
            name=NAME,
            kind=ServiceKind.JOB,
            label="Short LLM task",
            category="inference",
            requires=tokens,
            placement=tokens,
            uses_model=True,
        ),
    )
