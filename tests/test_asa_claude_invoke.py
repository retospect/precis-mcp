"""Tests for asa_bot.claude_invoke.invoke — the router-migration Phase 3 seam.

``invoke()`` now builds an ``LlmRequest`` and awaits
``precis.utils.llm.router.dispatch_async`` instead of hand-rolling
``asyncio.create_subprocess_exec``. These tests stub the ONE remaining real
subprocess boundary — ``precis.utils.claude_agent.run_claude_async`` — so
the full plumbing above it (``dispatch_async`` → the budget/admission/
local-serving gates → ``call_claude_agent_async`` → argv/env building) runs
for real, and only the actual OS-level ``claude`` binary spawn is faked.
This is the same "stub the lowest real boundary" idiom
``tests/test_llm_router.py``'s ``dispatch_async`` tests use, one level
lower (there they stub ``call_claude_agent_async`` itself).

No ``pytest-asyncio`` in this repo yet; ``asyncio.run()`` inside a plain
sync test is the lightest way to drive the coroutine.
"""

from __future__ import annotations

import asyncio
import dataclasses
import shlex
from types import SimpleNamespace
from typing import Any

import pytest

import precis.utils.claude_agent as claude_agent
from asa_bot.claude_invoke import ClaudeResult, invoke
from asa_bot.config import LLMConfig
from precis.utils.llm.failure import FailureClass


@pytest.fixture(autouse=True)
def _sandbox_oauth(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep OAuth resolution hermetic: no real ~/.claude_oauth_token, no
    real vault/DB round-trip (asa_bot.oauth.ensure_oauth_token's vault leg
    calls asa_bot.secrets.reveal_secret, which opens a real psycopg
    connection if PRECIS_DATABASE_URL is set — stub it out)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("asa_bot.secrets.reveal_secret", lambda name, **kw: None)
    # No agentlog write to a real DB from a unit test (gr540852).
    monkeypatch.setattr("asa_bot.claude_invoke._open_turn_log", lambda *a, **kw: None)


# The default LLMConfig command now pins ``--model local`` — the sentinel
# that routes a turn onto the router's BIG placement chain instead of the
# claude -p streaming lane these tests exercise. Pin a concrete claude id
# here so every streaming-lane test still drives the claude path; the
# chain lane has its own tests at the bottom of this module.
_CLAUDE_LANE_CMD = [
    "claude",
    "-p",
    "--max-turns",
    "100",
    "--model",
    "claude-opus-5-5",
    "--output-format",
    "stream-json",
    "--include-partial-messages",
]


def _cfg(**overrides: Any) -> LLMConfig:
    overrides.setdefault("command", list(_CLAUDE_LANE_CMD))
    return dataclasses.replace(LLMConfig(), **overrides)


def _events_stub(
    events: list[dict[str, Any]],
    *,
    env_sink: dict[str, str] | None = None,
) -> Any:
    """Build a fake ``run_claude_async`` that streams ``events`` to
    ``on_event`` (mirroring the real subprocess pump) and, if given,
    records the ``env`` kwarg it was called with into ``env_sink``."""

    async def fake_run_claude_async(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        if env_sink is not None:
            env_sink.update(kwargs.get("env") or {})
        on_event = kwargs.get("on_event")
        if on_event is not None:
            for evt in events:
                await on_event(evt)
        import json

        stdout = "\n".join(json.dumps(e) for e in events)
        return SimpleNamespace(stdout=stdout, stderr="")

    return fake_run_claude_async


def test_invoke_progress_events_env_and_result_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One realistic turn: on_progress fires the three documented event
    shapes in order, ASA_CONV_SLUG (+ cfg.env passthrough) lands in the
    subprocess env, and every ClaudeResult field is populated straight off
    the stream events."""
    events: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init", "session_id": "sess-abc"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__precis__get",
                        "input": {"kind": "paper", "id": "42"},
                    }
                ]
            },
        },
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Looking into it now."}]},
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": " Here are the details you asked for."}
                ]
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "total_cost_usd": 0.08,
            "num_turns": 3,
            "duration_ms": 4567,
            "result": "Looking into it now. Here are the details you asked for.",
            "usage": {
                "input_tokens": 120,
                "output_tokens": 45,
                "cache_read_input_tokens": 10,
                "cache_creation_input_tokens": 5,
            },
        },
    ]
    captured_env: dict[str, str] = {}
    monkeypatch.setattr(
        claude_agent, "run_claude_async", _events_stub(events, env_sink=captured_env)
    )

    progress: list[tuple] = []

    async def on_progress(evt: tuple) -> None:
        progress.append(evt)

    cfg = _cfg(env={"FOO": "bar"})
    result = asyncio.run(
        invoke(
            cfg,
            "system prompt",
            "user message",
            conv_slug="conv-1",
            on_progress=on_progress,
        )
    )

    assert isinstance(result, ClaudeResult)

    # ASA_CONV_SLUG lands in the actual subprocess env, alongside cfg.env.
    assert captured_env["ASA_CONV_SLUG"] == "conv-1"
    assert captured_env["FOO"] == "bar"

    # The three documented on_progress event shapes, in arrival order.
    assert progress[0] == (
        "tool_use",
        "mcp__precis__get",
        {"kind": "paper", "id": "42"},
    )
    assert progress[1] == ("text_partial", len("Looking into it now."))
    assert progress[2] == ("first_sentence", "Looking into it now.")
    full_text = "Looking into it now. Here are the details you asked for."
    assert progress[3] == ("text_partial", len(full_text))
    assert len(progress) == 4  # first_sentence only fires once

    # ClaudeResult fields, populated incrementally off the same events.
    assert result.text == full_text
    assert result.session_id == "sess-abc"
    assert result.tool_uses == ["mcp__precis__get"]
    assert result.stop_reason == "success"
    assert result.duration_ms == 4567
    assert result.input_tokens == 120
    assert result.output_tokens == 45
    assert result.cache_read_tokens == 10
    assert result.cache_creation_tokens == 5
    assert result.first_sentence == "Looking into it now."
    assert result.first_sentence_emitted is True
    assert result.error is None


def test_invoke_graceful_timeout_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real wall-clock timeout inside the router path is remapped onto
    asa_bot's original 'turn exceeded Ns timeout' message shape, not
    whatever wording the router transport itself uses."""

    async def fake_run_claude_async(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        timeout_s = kwargs.get("timeout_s")
        raise claude_agent.ClaudeAgentError(
            f"claude -p (agent · async) timed out after {timeout_s}s",
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(claude_agent, "run_claude_async", fake_run_claude_async)

    cfg = _cfg(turn_timeout_seconds=42)
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-2", on_progress=None))

    assert result.error == "turn exceeded 42s timeout"
    assert result.text == ""


def test_invoke_swallows_error_when_text_already_streamed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-zero exit that nonetheless streamed a partial/complete answer
    (recoverable exhaustion, a CLI-teardown quirk) is a silent success —
    mirrors the old hand-rolled path's ``rc != 0 and not result.text`` gate."""
    events: list[dict[str, Any]] = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "partial answer"}]},
        },
    ]

    async def fake_run_claude_async(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        on_event = kwargs.get("on_event")
        if on_event is not None:
            for evt in events:
                await on_event(evt)
        raise claude_agent.ClaudeAgentError(
            "claude -p (agent · async) exited 1: some teardown quirk",
            stdout="partial answer",
            stderr="some teardown quirk",
            returncode=1,
        )

    monkeypatch.setattr(claude_agent, "run_claude_async", fake_run_claude_async)

    cfg = _cfg()
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-3"))

    assert result.text == "partial answer"
    assert result.error is None


def test_invoke_surfaces_error_when_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-zero exit with nothing streamed IS surfaced as an error."""

    async def fake_run_claude_async(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        raise claude_agent.ClaudeAgentError(
            "claude -p (agent · async) exited 1: boom",
            stdout="",
            stderr="boom",
            returncode=1,
        )

    monkeypatch.setattr(claude_agent, "run_claude_async", fake_run_claude_async)

    cfg = _cfg()
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-4"))

    assert result.text == ""
    assert result.error is not None
    assert "boom" in result.error


def test_invoke_never_raises_on_unexpected_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """invoke() must never propagate an exception — bot.py's per-turn queue
    consumer has no fallback reply for a raised invoke()."""

    async def fake_run_claude_async(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        raise RuntimeError("something broke deep in the plumbing")

    monkeypatch.setattr(claude_agent, "run_claude_async", fake_run_claude_async)

    cfg = _cfg()
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-5"))

    assert isinstance(result, ClaudeResult)
    assert result.error is not None


def test_invoke_without_on_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """omitting on_progress (the cron path) still returns a populated result."""
    events: list[dict[str, Any]] = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "cron reply"}]},
        },
        {"type": "result", "subtype": "success", "result": "cron reply"},
    ]
    monkeypatch.setattr(claude_agent, "run_claude_async", _events_stub(events))

    cfg = _cfg()
    result = asyncio.run(
        invoke(cfg, "sys", "payload", conv_slug="conv-6", on_progress=None)
    )

    assert result.text == "cron reply"
    assert result.error is None


def test_invoke_denies_bash_and_write_tools_in_real_settings_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security regression (router-migration follow-up): the router's
    claude_agent transport hardcodes ``--permission-mode bypassPermissions``
    for every call, which auto-approves any tool NOT explicitly denied.
    asa_bot's deployed ``~/.claude/settings.json`` only ever pre-approved
    ``mcp__precis``/``Read``/``Glob``/``Grep``/``Agent`` (no TTY to approve
    anything else), so ``invoke()`` must thread an explicit
    ``disallowed_tools`` deny list through to the ACTUAL ``--settings``
    JSON string that reaches ``claude_agent.run_claude_async``'s argv — the
    real subprocess boundary, not just the Python-level ``LlmRequest``
    field. A prompt-injected "run `rm -rf`" or "edit this file" instruction
    from Discord must be denied by the CLI itself, not merely by asa_bot's
    own tool selection.

    This stubs ``run_claude_async`` (same lowest-real-boundary idiom as
    the other tests in this module) and inspects the ``argv`` it's called
    with — built for real by ``call_claude_agent_async`` ->
    ``_resolve_agent_args`` -> the ``--settings`` JSON blob — rather than
    asserting anything about the ``LlmRequest`` object itself.
    """
    import json

    captured_argv: list[str] = []

    async def fake_run_claude_async(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        captured_argv.extend(argv)
        return SimpleNamespace(stdout="", stderr="")

    monkeypatch.setattr(claude_agent, "run_claude_async", fake_run_claude_async)

    cfg = _cfg()
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-8", on_progress=None))

    assert result.error is None

    assert "--settings" in captured_argv
    settings_idx = captured_argv.index("--settings")
    settings_json = captured_argv[settings_idx + 1]
    settings_payload = json.loads(settings_json)
    deny = settings_payload["permissions"]["deny"]
    assert settings_payload["autoMemoryEnabled"] is False
    assert settings_payload["disableBundledSkills"] is True
    prompt = captured_argv[captured_argv.index("--append-system-prompt") + 1]
    assert "file a precis gripe" in prompt
    assert "Do not dispatch a coder" in prompt

    hook = settings_payload["hooks"]["SubagentStart"][0]["hooks"][0]
    assert hook["type"] == "command"
    printf, _, payload = shlex.split(hook["command"])
    assert printf == "printf"
    context = json.loads(payload)["hookSpecificOutput"]
    assert context["hookEventName"] == "SubagentStart"
    assert "immediately return a blocker" in context["additionalContext"]
    assert "Do not delegate" in context["additionalContext"]

    # Advertised built-in tool set: exactly the four pre-approved tools.
    assert captured_argv.count("--tools") == 1
    tools_idx = captured_argv.index("--tools")
    assert captured_argv[tools_idx + 1] == "Read,Glob,Grep,Agent"
    assert captured_argv.index("--") > tools_idx

    for tool in ("Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"):
        assert tool in deny, f"{tool} missing from real --settings deny list: {deny}"

    # Sanity: --permission-mode is untouched (still the router's
    # bypassPermissions default) — the deny list is the enforcement
    # mechanism here, not a permission-mode change.
    assert "--permission-mode" in captured_argv
    pm_idx = captured_argv.index("--permission-mode")
    assert captured_argv[pm_idx + 1] == "bypassPermissions"


def test_invoke_parses_model_and_max_turns_from_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live --model override spliced into cfg.command (bot._llm_with_override)
    and a non-default --max-turns are both honored, not just the tier default."""
    seen: dict[str, Any] = {}

    async def fake_call_claude_agent_async(prompt: str, **kwargs: Any) -> Any:
        seen["model"] = kwargs.get("model")
        seen["max_turns"] = kwargs.get("max_turns")
        from precis.utils.claude_agent import AgentResult

        return AgentResult(final_text="ok", cost_usd=0.01, duration_s=0.1, turns_used=1)

    monkeypatch.setattr(
        "precis.utils.llm.router.call_claude_agent_async",
        fake_call_claude_agent_async,
    )

    cfg = _cfg(
        command=[
            "claude",
            "-p",
            "--max-turns",
            "7",
            "--model",
            "claude-haiku-5-5",
            "--output-format",
            "stream-json",
        ]
    )
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-7"))

    assert seen["model"] == "claude-haiku-5-5"
    assert seen["max_turns"] == 7
    # This fake never calls on_event (unlike the other tests' subprocess-
    # level stub), so ClaudeResult.text is deliberately NOT populated from
    # LlmResult.text here — invoke() sources .text purely from the streamed
    # events, never from the router's aggregated result (see the module
    # docstring). No error either way: the call "succeeded".
    assert result.text == ""
    assert result.error is None


def test_invoke_falls_back_to_router_frontier_when_no_model_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``--model`` flag in ``cfg.command`` (gr193672-adjacent
    model-vocabulary-drift fix): the fallback resolves through the router's
    FRONTIER tier at call time, not a literal pinned in claude_invoke.py."""
    from precis.utils.llm.router import Tier, resolve_model

    seen: dict[str, Any] = {}

    async def fake_call_claude_agent_async(prompt: str, **kwargs: Any) -> Any:
        seen["model"] = kwargs.get("model")
        from precis.utils.claude_agent import AgentResult

        return AgentResult(final_text="ok", cost_usd=0.01, duration_s=0.1, turns_used=1)

    monkeypatch.setattr(
        "precis.utils.llm.router.call_claude_agent_async",
        fake_call_claude_agent_async,
    )

    cfg = _cfg(command=["claude", "-p", "--max-turns", "100"])
    asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-8"))

    assert seen["model"] == resolve_model(Tier.FRONTIER)


# ── the BIG-chain lane (`--model local`) ───────────────────────────────────


def _chain_stubs(monkeypatch: pytest.MonkeyPatch, llm_result: Any) -> dict[str, Any]:
    """Stub the chain lane's two seams — the runtime warm-up and the sync
    ``dispatch`` — capturing the LlmRequest it was handed. Also booby-trap
    the claude subprocess boundary so a chain turn that leaks onto the
    streaming lane fails loudly."""
    seen: dict[str, Any] = {}

    def fake_dispatch(req: Any) -> Any:
        seen["req"] = req
        return llm_result

    async def trap_run_claude_async(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        raise AssertionError("--model local must never spawn claude -p")

    monkeypatch.setattr("asa_bot.claude_invoke.warm_runtime", lambda: None)
    monkeypatch.setattr("asa_bot.claude_invoke.route", fake_dispatch)
    monkeypatch.setattr(claude_agent, "run_claude_async", trap_run_claude_async)
    return seen


def _llm_result(**overrides: Any) -> Any:
    from precis.utils.llm.router import LlmResult, Tier

    defaults: dict[str, Any] = {
        "text": "local answer",
        "cost_usd": 0.0,
        "turns_used": 2,
        "model": "deepseek/deepseek-v4-flash",
        "tier": Tier.BIG,
        "stop_reason": "stop",
        "duration_s": 1.5,
    }
    defaults.update(overrides)
    return LlmResult(**defaults)


def test_model_local_routes_via_chain_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--model local`` (the deployed default) takes the router's sync
    ``dispatch`` on Tier.BIG with NO model pin — the operator chain owns the
    model — and lifts the reply off the aggregated LlmResult (no event
    stream on the OSS transports)."""
    from precis.utils.llm.router import Tier

    seen = _chain_stubs(monkeypatch, _llm_result())

    cfg = _cfg(command=list(LLMConfig().command))  # the real default: --model local
    result = asyncio.run(invoke(cfg, "sys prompt", "hi", conv_slug="conv-9"))

    req = seen["req"]
    assert req.tier is Tier.BIG
    assert req.model is None
    assert req.tools_needed is True
    assert req.prompt == "hi"
    assert req.system_prompt is not None
    assert "file a precis gripe" in req.system_prompt
    assert "successful live edit response" in req.system_prompt
    assert 'get {"path": "memory/get", "id": "<memory handle>"}' in req.system_prompt
    assert req.system_prompt.endswith("\n\nsys prompt")
    assert req.mcp_config == cfg.mcp_config_path
    assert req.source == "asa_bot"

    assert result.text == "local answer"
    assert result.stop_reason == "stop"
    assert result.duration_ms == 1500
    assert result.error is None


def test_model_local_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _chain_stubs(monkeypatch, _llm_result())
    cfg = _cfg(command=["claude", "-p", "--model", "LOCAL"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-10"))
    assert "req" in seen
    assert result.text == "local answer"


def test_model_local_surfaces_error_without_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _chain_stubs(monkeypatch, _llm_result(text="", error="every rung failed"))
    cfg = _cfg(command=["claude", "-p", "--model", "local"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-11"))
    assert result.text == ""
    assert result.error == "every rung failed"


def test_model_local_swallows_error_with_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parity with the streaming lane's ``rc != 0 and not result.text`` gate:
    a failure that still produced an answer is a silent success."""
    _chain_stubs(monkeypatch, _llm_result(text="partial", error="max_turns exhausted"))
    cfg = _cfg(command=["claude", "-p", "--model", "local"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-12"))
    assert result.text == "partial"
    assert result.error is None


_CONTROL_STREAM = "".join(
    '{"type":"control_response","response":{"subtype":"success",'
    f'"request_id":"mcp-status-{n}","response":{{"mcpServers":'
    '[{"name":"precis","status":"pending"}]}}}\n'
    for n in range(1, 8)
)


def test_overlapping_turns_never_reply_with_control_plane_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr490201: a second message sent while the first is in flight.

    The second turn's claude rung fails the MCP readiness gate (``precis``
    still ``pending``); its stdout is the gate's ``control_response`` polls
    only. The real router fold (``_error_result``) and the chain lane must
    surface that as an error, never as the reply text.
    """
    import threading

    from precis.utils.claude_agent import ClaudeAgentError
    from precis.utils.llm.router import Tier, _error_result

    second_entered = threading.Event()
    calls: list[str] = []

    def fake_dispatch(req: Any) -> Any:
        calls.append(req.prompt)
        if req.prompt == "one":
            # Hold the first turn open until the second has started.
            assert second_entered.wait(timeout=10), "turns did not overlap"
            return _llm_result(text="first answer")
        second_entered.set()
        exc = ClaudeAgentError(
            "precis MCP not connected after 30s",
            stdout=_CONTROL_STREAM,
            mcp_not_ready=True,
            mcp_status={"precis": "pending"},
        )
        return _error_result(exc, model="claude-sonnet", tier=Tier.BIG)

    _chain_stubs(monkeypatch, None)
    monkeypatch.setattr("asa_bot.claude_invoke.route", fake_dispatch)
    cfg = _cfg(command=["claude", "-p", "--model", "local"])

    async def two_overlapping() -> list[ClaudeResult]:
        first = asyncio.create_task(invoke(cfg, "sys", "one", conv_slug="conv-o"))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(invoke(cfg, "sys", "two", conv_slug="conv-o"))
        return list(await asyncio.gather(first, second))

    first, second = asyncio.run(two_overlapping())
    assert sorted(calls) == ["one", "two"]
    assert first.text == "first answer"
    for result in (first, second):
        assert "control_response" not in result.text
        assert "mcp-status" not in result.text
    assert second.text == ""
    assert second.error is not None
    assert "MCP not connected" in second.error


def test_error_result_drops_preflight_stdout() -> None:
    """A gate refusal or missing CLI ran no model turn: its stdout is not
    answer text. Exhaustion keeps its partial stdout."""
    from precis.utils.claude_agent import ClaudeAgentError
    from precis.utils.llm.router import Tier, _error_result

    gate = ClaudeAgentError("gate", stdout=_CONTROL_STREAM, mcp_not_ready=True)
    assert _error_result(gate, model="m", tier=Tier.BIG).text == ""
    missing = ClaudeAgentError("no cli", stdout="x", binary_missing=True)
    assert _error_result(missing, model="m", tier=Tier.BIG).text == ""
    exhausted = ClaudeAgentError("max turns", stdout="partial", returncode=1)
    assert _error_result(exhausted, model="m", tier=Tier.BIG).text == "partial"


def test_model_local_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same never-raise contract as the streaming lane — bot.py has no
    fallback reply for a raised invoke()."""

    def boom(req: Any) -> Any:
        raise RuntimeError("chain plumbing broke")

    monkeypatch.setattr("asa_bot.claude_invoke.warm_runtime", lambda: None)
    monkeypatch.setattr("asa_bot.claude_invoke.route", boom)

    cfg = _cfg(command=["claude", "-p", "--model", "local"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-13"))
    assert isinstance(result, ClaudeResult)
    assert result.error is not None


# ── chain-lane executor lifecycle ───────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_chain_executor() -> Any:
    """Isolate the module-level chain-executor singleton per test — a
    prior test's built pool (or shutdown) mustn't leak into the next."""
    import asa_bot.claude_invoke as claude_invoke_mod

    yield
    claude_invoke_mod.shutdown_chain_executor()


def test_chain_executor_not_built_at_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """No thread pool exists until a chain-lane turn actually runs — the
    old module-level ``_CHAIN_EXECUTOR = ThreadPoolExecutor(...)`` spun one
    up just from importing the module."""
    import asa_bot.claude_invoke as claude_invoke_mod

    assert claude_invoke_mod._chain_executor is None


def test_chain_executor_built_lazily_on_first_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asa_bot.claude_invoke as claude_invoke_mod

    _chain_stubs(monkeypatch, _llm_result())
    cfg = _cfg(command=["claude", "-p", "--model", "local"])
    asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-14"))

    assert claude_invoke_mod._chain_executor is not None


def test_shutdown_chain_executor_is_idempotent() -> None:
    """Safe to call with nothing built (bot never ran a chain turn) or
    twice in a row (bot.run's finally block on a shutdown that never
    got that far)."""
    import asa_bot.claude_invoke as claude_invoke_mod

    claude_invoke_mod.shutdown_chain_executor()
    claude_invoke_mod.shutdown_chain_executor()
    assert claude_invoke_mod._chain_executor is None


def test_shutdown_chain_executor_rejects_new_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After shutdown, a subsequent chain-lane turn transparently gets a
    fresh pool rather than reusing (or erroring on) the closed one —
    ``shutdown_chain_executor`` tears down, it doesn't permanently disable."""
    import asa_bot.claude_invoke as claude_invoke_mod

    _chain_stubs(monkeypatch, _llm_result())
    cfg = _cfg(command=["claude", "-p", "--model", "local"])
    asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-15"))
    first = claude_invoke_mod._chain_executor
    assert first is not None

    claude_invoke_mod.shutdown_chain_executor()
    assert claude_invoke_mod._chain_executor is None

    asyncio.run(invoke(cfg, "sys", "hi", conv_slug="conv-16"))
    second = claude_invoke_mod._chain_executor
    assert second is not None
    assert second is not first


# ── budget degradation ladder (gr479851) ───────────────────────────────────

_QUOTA_MSG = "budget: claude quota low — paused until the window resets"


def _paused_result(tier: Any, reason_class: FailureClass = "quota") -> Any:
    from precis.utils.llm.router import LlmResult

    return LlmResult(
        text="",
        cost_usd=None,
        turns_used=None,
        model="m",
        tier=tier,
        error=_QUOTA_MSG,
        paused=True,
        reason_class=reason_class,
    )


def _ladder(
    monkeypatch: pytest.MonkeyPatch,
    *,
    paused: set[Any],
    local_model: str | None = "qwen-local",
    reason_class: FailureClass = "quota",
) -> list[Any]:
    """Fake both router seams; every tier in ``paused`` returns a breaker
    pause, any other answers. Returns the recorded LlmRequests in order."""
    from precis.utils.llm.router import LlmResult

    seen: list[Any] = []

    def _answer(req: Any) -> Any:
        seen.append(req)
        if req.tier in paused and req.placement != "local":
            return _paused_result(req.tier, reason_class)
        return LlmResult(
            text="answered",
            cost_usd=0.0,
            turns_used=1,
            model=req.model or "x",
            tier=req.tier,
        )

    async def fake_dispatch_async(req: Any) -> Any:
        res = _answer(req)
        if not res.paused and req.on_event is not None:
            await req.on_event(
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": res.text}]},
                }
            )
        return res

    monkeypatch.setattr("asa_bot.claude_invoke.warm_runtime", lambda: None)
    monkeypatch.setattr("asa_bot.claude_invoke.dispatch_async", fake_dispatch_async)
    monkeypatch.setattr("asa_bot.claude_invoke.route", _answer)
    monkeypatch.setattr(
        "asa_bot.claude_invoke.local_fallback_model",
        lambda *, tools_needed: local_model,
    )
    return seen


def test_budget_pause_frontier_degrades_to_big_with_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm.router import Tier

    seen = _ladder(monkeypatch, paused={Tier.FRONTIER})
    cfg = _cfg(command=["claude", "-p", "--model", "opus"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="c-d1"))

    assert [r.tier for r in seen] == [Tier.FRONTIER, Tier.BIG]
    assert seen[1].placement == "cloud"
    assert seen[1].degraded_from == "frontier"
    assert seen[0].degraded_from is None
    assert result.error is None
    assert result.text.startswith("answered")
    last = result.text.splitlines()[-1]
    assert last.startswith("-# answered on big (")
    assert "claude window is low" in last


def test_budget_pause_local_lane_degrades_through_medium_to_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm.router import Tier

    seen = _ladder(
        monkeypatch, paused={Tier.BIG, Tier.MEDIUM}, local_model="qwen-local"
    )
    cfg = _cfg(command=["claude", "-p", "--model", "local"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="c-d2"))

    assert [r.tier for r in seen] == [Tier.BIG, Tier.MEDIUM, Tier.BIG]
    assert seen[1].placement == "cloud"
    assert seen[1].degraded_from == "big"
    last_req = seen[2]
    assert last_req.placement == "local"
    assert last_req.model == "qwen-local"
    assert last_req.degraded_from == "big"
    assert result.error is None
    assert result.text.splitlines()[-1].startswith(
        "-# answered on local (`qwen-local`)"
    )


def test_pinned_claude_model_pause_is_explained_not_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm.router import Tier

    seen = _ladder(monkeypatch, paused={Tier.FRONTIER})
    cfg = _cfg(command=["claude", "-p", "--model", "opus"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="c-d3", pinned=True))

    assert [r.tier for r in seen] == [Tier.FRONTIER]
    assert result.error is not None
    assert _QUOTA_MSG in result.error
    assert "/model pin" in result.error
    assert "/status?tab=budget" in result.error


def test_pinned_local_still_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.utils.llm.router import Tier

    seen = _ladder(monkeypatch, paused={Tier.BIG})
    cfg = _cfg(command=["claude", "-p", "--model", "local"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="c-d4", pinned=True))

    assert len(seen) == 2
    assert result.error is None
    assert "-# answered on" in result.text


def test_all_paused_and_no_local_model_refuses_with_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.llm.router import Tier

    seen = _ladder(
        monkeypatch,
        paused={Tier.FRONTIER, Tier.BIG, Tier.MEDIUM},
        local_model=None,
    )
    cfg = _cfg(command=["claude", "-p", "--model", "opus"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="c-d5"))

    assert [r.tier for r in seen] == [Tier.FRONTIER, Tier.BIG, Tier.MEDIUM]
    assert result.text == ""
    assert result.error is not None
    assert _QUOTA_MSG in result.error
    assert "No smaller tier could serve" in result.error


def test_rate_pause_does_not_degrade(monkeypatch: pytest.MonkeyPatch) -> None:
    from precis.utils.llm.router import Tier

    seen = _ladder(monkeypatch, paused={Tier.FRONTIER}, reason_class="rate")
    cfg = _cfg(command=["claude", "-p", "--model", "opus"])
    result = asyncio.run(invoke(cfg, "sys", "hi", conv_slug="c-d6"))

    assert [r.tier for r in seen] == [Tier.FRONTIER]
    assert result.error == _QUOTA_MSG


# ── gr552866: the reply is an allowlist of the turn's final text ──────
#
# A turn's stream carries the whole transcript — tool_use inputs,
# tool_result echoes, subagent (``parent_tool_use_id``) turns, task and
# system notices. Only the main turn's own text blocks may reach the
# reply. The gripe's posted message was the full turn: internal tool
# content reached the outgoing text through ``str()`` on a non-string
# ``result`` field and through sidechain assistant events accumulating
# unchecked.


def _bg_dispatch_events(
    final_text: str | None = "Research dispatched.",
) -> list[dict[str, Any]]:
    """The stream-json of a background-agent dispatch turn (gr552866).

    Mirrors the real shape: the ``Agent(run_in_background)`` dispatch is
    an assistant ``tool_use`` block, its launch ack returns as a user
    ``tool_result``, the task's own internal turns stream through tagged
    ``parent_tool_use_id`` (its text, tool calls and results are
    INTERNAL), a lifecycle ``system`` subtype arrives, and the terminal
    ``result`` carries the reply.
    """
    events: list[dict[str, Any]] = [
        {"type": "system", "subtype": "init", "session_id": "sess-bg"},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bg1",
                        "name": "Agent",
                        "input": {
                            "subagent_type": "researcher",
                            "run_in_background": True,
                            "prompt": "INTERNAL-DISPATCH-BRIEF",
                        },
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_bg1",
                        "content": "INTERNAL-LAUNCH-ACK",
                    }
                ]
            },
        },
        {"type": "system", "subtype": "task_started", "task_id": "task-9"},
        {
            "type": "assistant",
            "parent_tool_use_id": "toolu_bg1",
            "message": {
                "content": [
                    {"type": "text", "text": "INTERNAL-AGENT-PROSE"},
                    {
                        "type": "tool_use",
                        "name": "mcp__perplexity__search",
                        "input": {"query": "INTERNAL-QUERY"},
                    },
                ]
            },
        },
        {
            "type": "user",
            "parent_tool_use_id": "toolu_bg1",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_x",
                        "content": "INTERNAL-TOOL-RESULT",
                    }
                ]
            },
        },
    ]
    if final_text is not None:
        events.append(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": final_text}]},
            }
        )
    events.append({"type": "result", "subtype": "success", "result": final_text})
    return events


def test_bg_dispatch_turn_replies_only_with_main_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr552866: the backgrounded task's own turns — streamed through
    tagged ``parent_tool_use_id`` — used to land in the reply: prose,
    tool names and all. Only the main turn's text may surface."""
    monkeypatch.setattr(
        claude_agent, "run_claude_async", _events_stub(_bg_dispatch_events())
    )
    progress: list[tuple] = []

    async def on_progress(evt: tuple) -> None:
        progress.append(evt)

    result = asyncio.run(
        invoke(_cfg(), "sys", "hi", conv_slug="conv-bg1", on_progress=on_progress)
    )

    assert result.text == "Research dispatched."
    assert result.tool_uses == ["Agent"]
    # No sidechain event fed progress either — internal tool calls stay
    # internal (the task's dispatch is all a user should see).
    emitted_tools = [p[1] for p in progress if p[0] == "tool_use"]
    assert emitted_tools == ["Agent"]
    for marker in (
        "INTERNAL-AGENT-PROSE",
        "INTERNAL-QUERY",
        "INTERNAL-TOOL-RESULT",
        "INTERNAL-LAUNCH-ACK",
        "INTERNAL-DISPATCH-BRIEF",
    ):
        assert marker not in result.text


def test_turn_with_only_internal_content_yields_no_raw_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr552866: a turn that streamed only the dispatch and the task's
    internal turns — no main-agent text at all — yields an empty reply
    (bot.py renders it as the neutral "(no reply — …)" status), never
    the task's internal transcript."""
    monkeypatch.setattr(
        claude_agent,
        "run_claude_async",
        _events_stub(_bg_dispatch_events(final_text=None)),
    )

    result = asyncio.run(
        invoke(_cfg(), "sys", "hi", conv_slug="conv-bg2", on_progress=None)
    )

    assert result.text == ""
    assert result.error is None
    assert result.tool_uses == ["Agent"]


def test_result_event_block_list_yields_only_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr552866 repro — the posted message itself: a ``result`` field
    arriving as the final message's content blocks went through
    ``str()``, so the reply was the raw repr of tool_use/tool_result
    blocks. Only its ``text`` blocks may land."""
    events: list[dict[str, Any]] = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Agent",
                        "input": {"prompt": "INTERNAL-BRIEF"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "content": "INTERNAL-RESULT"}]
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "result": [
                {"type": "text", "text": "Done."},
                {
                    "type": "tool_use",
                    "name": "Agent",
                    "input": {"prompt": "INTERNAL-BRIEF"},
                },
                {"type": "tool_result", "content": "INTERNAL-RESULT"},
            ],
        },
    ]
    monkeypatch.setattr(claude_agent, "run_claude_async", _events_stub(events))

    result = asyncio.run(
        invoke(_cfg(), "sys", "hi", conv_slug="conv-bg3", on_progress=None)
    )

    assert result.text == "Done."
    for marker in ("tool_use", "tool_result", "INTERNAL-BRIEF", "INTERNAL-RESULT"):
        assert marker not in result.text


def test_user_tool_result_events_never_reach_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tool_result echoes — main-turn or sidechain — are ignored wholesale:
    a partial stream (no result event) still ends with only main text."""
    events: list[dict[str, Any]] = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "safe answer"}]},
        },
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "content": "INTERNAL-RESULT"}]
            },
            "tool_use_result": {"stdout": "INTERNAL-RESULT"},
        },
        # No result event — a truncated/partial stream.
    ]
    monkeypatch.setattr(claude_agent, "run_claude_async", _events_stub(events))

    result = asyncio.run(
        invoke(_cfg(), "sys", "hi", conv_slug="conv-bg4", on_progress=None)
    )

    assert result.text == "safe answer"
    assert "INTERNAL-RESULT" not in result.text
