"""Tests for :mod:`precis.utils.claude_agent`.

Same stub-binary pattern :mod:`precis.utils.claude_p` already uses
for testing: set ``PRECIS_CLAUDE_BIN`` to a tiny shell script that
emits a deterministic stdout / stderr / exit code. No real claude
binary required.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import sys
import textwrap
from pathlib import Path
from typing import Any, cast

import pytest

from precis.store import Store
from precis.utils.claude_agent import (
    AgentResult,
    ClaudeAgentError,
    InertDenyListError,
    call_claude_agent,
    call_claude_agent_async,
    compact_stream_transcript,
)


@pytest.fixture
def stub_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Yield a writable path. Tests fill it with a tiny stub script."""
    path = tmp_path / "claude_stub.sh"
    monkeypatch.setenv("PRECIS_CLAUDE_BIN", str(path))
    return path


def _write_stream_stub(path: Path, *, stdout: str, exit_code: int = 0) -> None:
    """Stub that emits a verbatim (possibly multi-line) stdout payload.

    ``_write_stub`` inlines ``stdout`` into a ``textwrap.dedent``'d heredoc,
    which mangles a multi-line ``stream-json`` body (continuation lines have
    no indent, so dedent strips nothing and the shebang keeps its leading
    spaces). Stash the payload in a sidecar file and ``cat`` it instead.
    """
    import shlex

    payload = path.parent / (path.name + ".out")
    payload.write_text(stdout, encoding="utf-8")
    path.write_text(
        f"#!/usr/bin/env bash\ncat {shlex.quote(str(payload))}\nexit {exit_code}\n",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)


def _write_stub(
    path: Path, *, stdout: str = "", stderr: str = "", exit_code: int = 0
) -> None:
    """Write a bash stub that echoes the given streams and exits."""
    body = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        cat <<'STDOUT_EOF'
        {stdout}
        STDOUT_EOF
        cat <<'STDERR_EOF' >&2
        {stderr}
        STDERR_EOF
        exit {exit_code}
        """
    )
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)


# ── happy path ────────────────────────────────────────────────────


def test_returns_stdout_in_final_text(stub_bin: Path) -> None:
    _write_stub(stub_bin, stdout="agent did the thing.")
    res = call_claude_agent("do the thing")
    assert isinstance(res, AgentResult)
    assert "agent did the thing" in res.final_text


def test_extracts_cost_from_stderr(stub_bin: Path) -> None:
    _write_stub(
        stub_bin,
        stdout="done",
        stderr="Cost: $0.0123 (model claude-sonnet-4-6)",
    )
    res = call_claude_agent("do something")
    assert res.cost_usd == 0.0123


def test_extracts_turns_from_stderr(stub_bin: Path) -> None:
    _write_stub(
        stub_bin,
        stdout="done",
        stderr="agent finished. turns: 7. Cost: $0.05",
    )
    res = call_claude_agent("do work")
    assert res.turns_used == 7
    assert res.cost_usd == 0.05


def test_cost_is_none_when_stderr_silent(stub_bin: Path) -> None:
    _write_stub(stub_bin, stdout="done", stderr="")
    res = call_claude_agent("hi")
    assert res.cost_usd is None
    assert res.turns_used is None


def test_duration_is_positive(stub_bin: Path) -> None:
    _write_stub(stub_bin, stdout="done")
    res = call_claude_agent("hi")
    assert res.duration_s >= 0


# ── failure surfaces ──────────────────────────────────────────────


def test_nonzero_exit_raises_with_context(stub_bin: Path) -> None:
    _write_stub(
        stub_bin,
        stdout="partial",
        stderr="boom: model unavailable",
        exit_code=2,
    )
    with pytest.raises(ClaudeAgentError) as exc_info:
        call_claude_agent("do")
    err = exc_info.value
    assert err.returncode == 2
    assert "boom" in err.stderr
    assert err.stdout.strip() == "partial"


def _stream(events: list[dict]) -> str:
    """Render a list of stream-json events to a newline-delimited body."""
    import json

    return "\n".join(json.dumps(e) for e in events)


def test_max_turns_exit1_recovers_partial(stub_bin: Path) -> None:
    """A ``--max-turns`` cutoff exits 1 with a stream-json result event.

    That is a *resumable exhaustion*, not a crash: the agent ran and
    produced a partial answer + telemetry. ``call_claude_agent`` must
    return it, not raise (which surfaced "⚠️ thinking failed: …exited 1:"
    to the follow-up reader)."""
    stdout = _stream(
        [
            {"type": "system", "subtype": "init"},
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "partial answer"}]},
            },
            {
                "type": "result",
                "subtype": "error_max_turns",
                "is_error": True,
                "total_cost_usd": 0.19,
                "num_turns": 20,
                "result": "partial answer",
            },
        ]
    )
    _write_stream_stub(stub_bin, stdout=stdout, exit_code=1)
    res = call_claude_agent("do")  # must not raise
    assert res.final_text == "partial answer"
    assert res.cost_usd == 0.19
    assert res.turns_used == 20


def test_budget_cap_exit1_recovers(stub_bin: Path) -> None:
    """The ``--max-budget-usd`` cap is likewise a resumable exhaustion."""
    stdout = _stream(
        [
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "capped reply"}]},
            },
            {
                "type": "result",
                "subtype": "error_max_budget",
                "is_error": True,
                "total_cost_usd": 2.0,
                "num_turns": 7,
                "result": "capped reply",
            },
        ]
    )
    _write_stream_stub(stub_bin, stdout=stdout, exit_code=1)
    res = call_claude_agent("do")
    assert res.final_text == "capped reply"
    assert res.cost_usd == 2.0


def test_max_turns_falls_back_to_assistant_text(stub_bin: Path) -> None:
    """When the result event has no usable ``result`` string, the final
    text comes from the last assistant message — not the raw JSON stream."""
    stdout = _stream(
        [
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "the real answer"}]},
            },
            {
                "type": "result",
                "subtype": "error_max_turns",
                "is_error": True,
                "total_cost_usd": 0.1,
                "num_turns": 20,
                "result": None,
            },
        ]
    )
    _write_stream_stub(stub_bin, stdout=stdout, exit_code=1)
    res = call_claude_agent("do")
    assert res.final_text == "the real answer"
    assert "{" not in res.final_text  # not the raw JSON stream


def test_completed_turn_with_nonzero_exit_recovers(stub_bin: Path) -> None:
    """A run whose result event says it ``completed`` its turn but the CLI
    still exits 1 (a process/teardown artifact seen on the web "ask &
    think" path) is recovered — surface the answer, not a bare
    "⚠️ thinking failed: …exited 1: (terminal_reason=completed)"."""
    stdout = _stream(
        [
            {
                "type": "result",
                "terminal_reason": "completed",
                "total_cost_usd": 0.3,
                "num_turns": 4,
                "result": "the completed answer",
            },
        ]
    )
    _write_stream_stub(stub_bin, stdout=stdout, exit_code=1)
    res = call_claude_agent("do")
    assert res.final_text == "the completed answer"


def test_error_during_execution_still_raises_with_reason(stub_bin: Path) -> None:
    """A genuine runtime error is NOT recovered — it re-raises, and the
    terminal reason is folded into the message (the CLI's bare "exited 1:"
    has empty stderr for stream-json errors)."""
    stdout = _stream(
        [
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "num_turns": 3,
            },
        ]
    )
    _write_stream_stub(stub_bin, stdout=stdout, exit_code=1)
    with pytest.raises(ClaudeAgentError, match="error_during_execution"):
        call_claude_agent("do")


def test_missing_binary_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRECIS_CLAUDE_BIN", "/nonexistent/claude/binary")
    with pytest.raises(ClaudeAgentError, match="not found"):
        call_claude_agent("do")


def test_timeout_raises(stub_bin: Path) -> None:
    # Stub that sleeps longer than the timeout.
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            sleep 5
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    with pytest.raises(ClaudeAgentError, match="timed out"):
        call_claude_agent("do", timeout_s=0.5)


# ── flag plumbing ─────────────────────────────────────────────────


def test_system_prompt_path_is_read(stub_bin: Path, tmp_path: Path) -> None:
    """Pass a Path; the wrapper reads it and forwards as text."""
    soul = tmp_path / "soul.md"
    soul.write_text("you are asa", encoding="utf-8")

    # Stub echoes its argv to stdout so we can check the flag landed.
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)

    res = call_claude_agent("do", system_prompt=soul)
    assert "--append-system-prompt" in res.final_text
    assert "you are asa" in res.final_text


def test_mcp_config_adds_flag_and_strict(stub_bin: Path, tmp_path: Path) -> None:
    mcp = tmp_path / "mcp.json"
    mcp.write_text("{}", encoding="utf-8")
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)

    res = call_claude_agent("do", mcp_config=mcp)
    assert "--mcp-config" in res.final_text
    assert "--strict-mcp-config" in res.final_text


def _argv_for(
    output_format: str,
    extra_args: tuple[str, ...] = (),
    envelope: Any | None = None,
    mcp_config: Any = None,
) -> list[str]:
    from precis.utils.claude_agent import _resolve_agent_args

    _, args, *_ = _resolve_agent_args(
        prompt="hi",
        model="claude-opus-5-5",
        system_prompt=None,
        mcp_config=mcp_config,
        max_turns=5,
        timeout_s=10.0,
        max_usd=1.0,
        permission_mode="bypassPermissions",
        output_format=output_format,
        bare=False,
        disallowed_tools=(),
        envelope=envelope,
        extra_args=extra_args,
    )
    return args


def test_stream_json_output_adds_verbose() -> None:
    """``claude -p --output-format stream-json`` requires ``--verbose`` or the
    CLI exits 1 ("requires --verbose"). The argv builder must add it centrally
    so the router/asa_bot streaming path (which passes no extra_args) is valid.
    """
    assert _argv_for("stream-json").count("--verbose") == 1


def test_stream_json_verbose_not_duplicated() -> None:
    """A caller that still passes ``--verbose`` via extra_args must not get a
    second copy from the centralized add."""
    assert _argv_for("stream-json", ("--verbose",)).count("--verbose") == 1


def test_text_output_omits_verbose() -> None:
    """The default ``text`` output format needs no ``--verbose``."""
    assert _argv_for("text").count("--verbose") == 0


def test_scout_envelope_argv_carries_tools_allowlist() -> None:
    """td573740: a named envelope's ``builtin_tools`` lands as one
    comma-joined ``--tools`` value, placed before the ``--`` sentinel."""
    from precis.workers.envelope import ENVELOPES

    argv = _argv_for("text", envelope=ENVELOPES["scout"])
    assert argv[argv.index("--tools") + 1] == "WebSearch"
    assert argv.index("--tools") < argv.index("--")


def test_scout_envelope_argv_names_no_tool_but_websearch() -> None:
    """td573740 (COORDINATOR ruling): the scout allowlist is WebSearch
    ALONE — WebFetch stays out because it fetches from the worker host
    with no SSRF guard. Pin that no other tool name reaches the argv."""
    from precis.workers.envelope import ENVELOPES

    argv = _argv_for("text", envelope=ENVELOPES["scout"])
    tools = argv[argv.index("--tools") + 1].split(",")
    assert tools == ["WebSearch"]
    assert "WebFetch" not in argv


def test_scout_envelope_argv_pins_empty_mcp_config() -> None:
    """td573740: a ``builtin_tools`` envelope runs with NO MCP server —
    an inline empty server map under ``--strict-mcp-config``, so ambient
    user-scope MCP servers on the worker host can't load either."""
    import json

    from precis.workers.envelope import ENVELOPES

    argv = _argv_for("text", envelope=ENVELOPES["scout"])
    assert json.loads(argv[argv.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert "--strict-mcp-config" in argv
    # ``--`` stays last: the prompt is still the sole trailing positional.
    assert argv.index("--mcp-config") < argv.index("--")


def test_scout_envelope_rejects_an_mcp_config() -> None:
    """A ``builtin_tools`` envelope takes no MCP config — passing one
    refuses closed rather than boxing the agent with a server the
    envelope forbids."""
    from precis.utils.claude_agent import EnvelopeMcpError
    from precis.workers.envelope import ENVELOPES

    with pytest.raises(EnvelopeMcpError):
        _argv_for("text", envelope=ENVELOPES["scout"], mcp_config="x.json")


def test_fenced_envelope_never_takes_the_container_path(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """td573740 round-3 MUST: a ``builtin_tools`` envelope runs
    in-process even with the container probe green — the container seam
    would rebase the empty inline ``--mcp-config`` onto the baked
    precis MCP and inject a DSN, silently re-opening the box."""
    import precis.utils.claude_agent as ca
    from precis.workers.envelope import ENVELOPES
    from precis.workers.executors import agent_container

    monkeypatch.setattr(agent_container, "container_agent_enabled", lambda: True)
    monkeypatch.setattr(
        agent_container, "container_capability_ok", lambda *a, **k: True
    )
    rebase_calls: list[list[str]] = []

    def _spy_rebase(args: list[str]) -> list[str]:
        rebase_calls.append(args)
        return args

    monkeypatch.setattr(agent_container, "_rebase_mcp_config", _spy_rebase)
    monkeypatch.setattr(
        agent_container,
        "containerize_claude_argv",
        lambda *a, **k: pytest.fail("container argv built for a fenced run"),
    )
    # No DSN in the ambient env; if the container branch ran anyway it
    # would pull the adopted DSN and inject it — spy on that pull.
    monkeypatch.delenv("PRECIS_DATABASE_URL", raising=False)
    from precis import secrets as _secrets

    monkeypatch.setattr(_secrets, "get_adopted_dsn", lambda: "postgresql://x@h/db")
    _write_stub(stub_bin, stdout="done")
    seen: dict[str, Any] = {}
    real_run_claude = ca.run_claude

    def _spy(argv: list[str], **kw: Any) -> Any:
        seen["argv"] = argv
        seen["env"] = kw.get("env")
        return real_run_claude(argv, **kw)

    monkeypatch.setattr(ca, "run_claude", _spy)
    res = ca.call_claude_agent("do", envelope=ENVELOPES["scout"])
    assert "done" in res.final_text
    assert rebase_calls == []
    # In-process argv: the stub binary, not a docker/podman wrapper.
    assert seen["argv"][0] == str(stub_bin)
    assert "PRECIS_DATABASE_URL" not in (seen["env"] or {})


def test_fenced_envelope_with_require_container_fails_closed(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``builtin_tools`` run is in-process only — a caller that needs
    the container can't be satisfied and the job refuses closed with a
    fixed error, never falling back to an unboxed host run."""
    import precis.utils.claude_agent as ca
    from precis.utils.claude_agent import EnvelopeMcpError
    from precis.workers.envelope import ENVELOPES
    from precis.workers.executors import agent_container

    monkeypatch.setattr(agent_container, "container_agent_enabled", lambda: True)
    monkeypatch.setattr(
        agent_container, "container_capability_ok", lambda *a, **k: True
    )
    _write_stub(stub_bin, stdout="done")
    with pytest.raises(EnvelopeMcpError):
        ca.call_claude_agent("do", envelope=ENVELOPES["scout"], require_container=True)


def test_fenced_argv_check_rejects_a_rewritten_mcp_config() -> None:
    """Exec-boundary check (td573740 round-3): whatever path assembled
    the final argv, a fenced run's ``--mcp-config`` may only carry the
    inline empty server map — a rewrite re-adding a server raises
    ``EnvelopeMcpError`` instead of exec-ing."""
    import precis.utils.claude_agent as ca
    from precis.utils.claude_agent import EnvelopeMcpError

    good = [
        "claude",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--strict-mcp-config",
        "--",
        "p",
    ]
    ca._assert_fenced_argv(good)
    for bad_argv in (
        ["claude", "--mcp-config", "/etc/precis/agent-mcp.json", "--", "p"],
        ["claude", "--mcp-config", "x.json", "--", "p"],
        ["claude", "--strict-mcp-config", "--", "p"],  # flag missing
        ["claude", "--mcp-config"],  # bare, no value
        [
            "claude",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--mcp-config",
            "x.json",
            "--",
            "p",
        ],
        # td573740 round 4: the boundary check must not depend on
        # today's callers assembling the flag well.
        [  # joined form smuggled in after the empty config
            "claude",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--strict-mcp-config",
            "--mcp-config=/etc/precis/agent-mcp.json",
            "--",
            "p",
        ],
        [  # joined form as the only flag
            "claude",
            "--mcp-config=x.json",
            "--strict-mcp-config",
            "--",
            "p",
        ],
        [  # the flag is variadic — a second value rides it
            "claude",
            "--mcp-config",
            '{"mcpServers":{}}',
            "extra.json",
            "--strict-mcp-config",
            "--",
            "p",
        ],
        [  # missing --strict-mcp-config
            "claude",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--",
            "p",
        ],
        [  # strict present but not guarding the flag
            "claude",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--",
            "p",
        ],
    ):
        with pytest.raises(EnvelopeMcpError):
            ca._assert_fenced_argv(bad_argv)


def test_no_envelope_no_mcp_config_leaves_argv_clean() -> None:
    """Dark path: no envelope and no ``mcp_config`` → no MCP flag at all —
    byte-identical to before the envelope machinery existed."""
    argv = _argv_for("text")
    assert "--mcp-config" not in argv
    assert "--strict-mcp-config" not in argv


def test_no_envelope_no_tools_flag() -> None:
    """Open default stays byte-identical: no envelope → no ``--tools``."""
    assert "--tools" not in _argv_for("text")


def test_prompt_is_last_positional_after_sentinel() -> None:
    """The prompt must be the final argv token, immediately preceded by a
    ``--`` end-of-options sentinel. asa_bot passes raw Discord messages through
    as the prompt; without ``--`` any message beginning with ``-`` is parsed by
    claude's Commander.js CLI as an option (Tom Pepper's ``-- MARK --`` turn
    exited the binary 1 with "unknown option '-- MARK --'")."""
    argv = _argv_for("text")
    assert argv[-1] == "hi"
    assert argv[-2] == "--"
    # Exactly one sentinel — the prompt is the only thing after it.
    assert argv.count("--") == 1


def test_leading_dash_prompt_survives_after_sentinel() -> None:
    """A prompt beginning with a dash lands after ``--`` as a positional, not
    parsed as a flag — the exact argument-injection case."""
    from precis.utils.claude_agent import _resolve_agent_args

    for hostile in ("-- MARK --", "--dangerously-skip-permissions", "-rf /"):
        _, argv, *_ = _resolve_agent_args(
            prompt=hostile,
            model="claude-opus-5-5",
            system_prompt=None,
            mcp_config=None,
            max_turns=5,
            timeout_s=10.0,
            max_usd=1.0,
            permission_mode="bypassPermissions",
            output_format="text",
            bare=False,
            disallowed_tools=(),
            envelope=None,
            extra_args=(),
        )
        assert argv[-1] == hostile
        assert argv[-2] == "--"


def test_bare_flag_emitted_when_requested(stub_bin: Path) -> None:
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do", bare=True)
    assert "--bare" in res.final_text


def test_disallowed_tools_joined(stub_bin: Path) -> None:
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do", disallowed_tools=("WebFetch", "WebSearch"))
    # Deny rules ride via ``--settings`` JSON, not the variadic
    # ``--disallowed-tools`` flag — see the long comment in
    # claude_agent.py for the Commander.js variadic story.
    assert "--settings" in res.final_text
    assert '"deny"' in res.final_text
    assert "WebFetch" in res.final_text
    assert "WebSearch" in res.final_text


def _write_argv_env_stub(path: Path) -> None:
    """Stub echoing argv then ``PRECIS_MCP_DB_ROLE`` from the env."""
    path.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            printf 'DB_ROLE=%s\\n' "${PRECIS_MCP_DB_ROLE:-unset}"
            """
        ),
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_envelope_param_merges_tier1_deny(stub_bin: Path) -> None:
    """An explicit envelope drops the mutate verbs + fetch tools (slice 8)."""
    from precis.workers.envelope import Envelope

    _write_argv_env_stub(stub_bin)
    res = call_claude_agent("do", envelope=Envelope(write="none", egress="none"))
    argv = res.final_text.splitlines()
    assert "--settings" in argv
    deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
    # ``put`` stays callable under write=none (gripe carve-out, enforced in
    # dispatch + the DB role); the other mutate verbs are denied.
    assert "mcp__precis__put" not in deny
    assert "mcp__precis__edit" in deny
    assert "WebFetch" in deny
    # tier 2: the read-only role is advertised to the spawned MCP server.
    assert "DB_ROLE=agent_ro" in res.final_text


def test_envelope_merges_with_explicit_disallowed(stub_bin: Path) -> None:
    """Envelope deny list unions with a caller's ``disallowed_tools``."""
    from precis.workers.envelope import Envelope

    _write_argv_env_stub(stub_bin)
    res = call_claude_agent(
        "do",
        disallowed_tools=("Bash",),
        envelope=Envelope(write="none"),
    )
    assert "Bash" in res.final_text
    assert "mcp__precis__delete" in res.final_text


def test_active_scope_envelope_applies_without_param(stub_bin: Path) -> None:
    """The executor-scoped envelope is picked up when no param is passed."""
    from precis.workers.envelope import Envelope, envelope_scope

    _write_argv_env_stub(stub_bin)
    with envelope_scope(Envelope(egress="none")):
        res = call_claude_agent("do")
    assert "WebFetch" in res.final_text
    assert "WebSearch" in res.final_text


def test_default_envelope_denies_nothing_and_no_role(stub_bin: Path) -> None:
    """No envelope, no scope → today's behavior: no deny, role unset."""
    _write_argv_env_stub(stub_bin)
    res = call_claude_agent("do")
    assert "--settings" not in res.final_text
    assert "DB_ROLE=unset" in res.final_text


def test_write_none_envelope_gets_ro_friction_footer(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gr516603: a ``write:none`` run gets the always-on ro friction
    nudge, including when write-capable sampling is disabled."""
    from precis.workers.envelope import Envelope

    monkeypatch.setenv("PRECIS_FRICTION_REFLECT_SAMPLE_RATE", "0")
    _write_argv_env_stub(stub_bin)
    res = call_claude_agent("do", envelope=Envelope(write="none"), mcp_config="m.json")
    assert "--append-system-prompt" in res.final_text
    assert "friction: none" in res.final_text
    assert "source:agent_ro" in res.final_text
    # The rw footer (tags= + friction-model) is NOT what was appended.
    assert "friction-model" not in res.final_text


@pytest.mark.parametrize(("rate", "sampled"), [("0", False), ("1", True)])
def test_write_full_envelope_samples_footer(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch, rate: str, sampled: bool
) -> None:
    from precis.workers.envelope import Envelope

    monkeypatch.setenv("PRECIS_FRICTION_REFLECT_SAMPLE_RATE", rate)
    _write_argv_env_stub(stub_bin)
    res = call_claude_agent("do", envelope=Envelope(write="full"), mcp_config="m.json")
    assert ("friction-model" in res.final_text) is sampled


# ── PRECIS_MCP_PROFILE=command inert-deny guard (backlog stopgap) ──
# The closed agent-deny-lists spec, option 2 (open gaps: gr503441).


def test_command_profile_precis_verb_deny_refuses(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``command`` profile + a ``mcp__precis__*`` deny → refuse outright.

    The name would match nothing under the collapsed single-tool surface;
    the guard converts that silent capability grant into a visible refusal
    naming the profile, the inert deny name(s), and the tracking doc.
    """
    monkeypatch.setenv("PRECIS_MCP_PROFILE", "command")
    with pytest.raises(InertDenyListError) as excinfo:
        call_claude_agent("do", disallowed_tools=("mcp__precis__delete",))
    msg = str(excinfo.value)
    assert "command" in msg
    assert "mcp__precis__delete" in msg
    assert "_refuse_envelope_denied_verb" in msg


def test_command_profile_envelope_deny_refuses(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard also catches a precis-verb deny arriving via the envelope
    (not just an explicit ``disallowed_tools=``) — same merge point."""
    from precis.workers.envelope import Envelope

    monkeypatch.setenv("PRECIS_MCP_PROFILE", "command")
    with pytest.raises(InertDenyListError):
        call_claude_agent("do", envelope=Envelope(write="none"))


def test_command_profile_builtin_only_deny_allowed(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``command`` profile + a built-in-only deny (no precis verb) → runs
    normally. ``WebFetch``/``WebSearch`` are registered identically under
    both profiles, so there's nothing inert to refuse."""
    monkeypatch.setenv("PRECIS_MCP_PROFILE", "command")
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do", disallowed_tools=("WebFetch", "WebSearch"))
    assert "--settings" in res.final_text
    assert "WebFetch" in res.final_text


def test_typed_profile_precis_verb_deny_unchanged(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``typed`` profile (explicit) + a ``mcp__precis__*`` deny → unchanged
    behavior, the deny rides through as before."""
    monkeypatch.setenv("PRECIS_MCP_PROFILE", "typed")
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do", disallowed_tools=("mcp__precis__delete",))
    assert "--settings" in res.final_text
    assert "mcp__precis__delete" in res.final_text


def test_unset_profile_precis_tool_deny_rides_through(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``PRECIS_MCP_PROFILE`` set (the deploy default) + a deny of a tool
    the default surface serves → the deny rides through. ``dispatch`` is the
    implicit default both here and in ``server.py::_mcp_profile``."""
    monkeypatch.delenv("PRECIS_MCP_PROFILE", raising=False)
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do", disallowed_tools=("mcp__precis__destroy",))
    assert "--settings" in res.final_text
    assert "mcp__precis__destroy" in res.final_text


# ── the inert-deny check, generalised over the three profiles ──────────
# A deny of a tool the active profile does not serve matches nothing: the
# agent keeps the capability. Deny lists name both generations of write tool
# (``put edit delete tag link`` and ``create destroy share``); the check
# refuses a typo, anything per-verb under ``command``, and a list whose
# precis names the active profile serves none of.

_BOTH_GENERATIONS = (
    "mcp__precis__put",
    "mcp__precis__edit",
    "mcp__precis__delete",
    "mcp__precis__tag",
    "mcp__precis__link",
    "mcp__precis__create",
    "mcp__precis__destroy",
    "mcp__precis__share",
)


@pytest.mark.parametrize("profile", ["typed", "dispatch", None])
def test_both_generation_deny_list_passes_every_profile(
    profile: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils.claude_agent import _check_deny_list_profile_safety

    if profile is None:
        monkeypatch.delenv("PRECIS_MCP_PROFILE", raising=False)
    else:
        monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
    _check_deny_list_profile_safety(["WebFetch", *_BOTH_GENERATIONS])


@pytest.mark.parametrize(
    "deny",
    [
        # legacy-only list on dispatch, the fail-open case this slice closes
        ["mcp__precis__edit", "mcp__precis__delete"],
        ["mcp__precis__put", "mcp__precis__share"],
    ],
)
def test_dispatch_profile_refuses_a_legacy_only_deny_list(
    deny: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils.claude_agent import _check_deny_list_profile_safety

    monkeypatch.setenv("PRECIS_MCP_PROFILE", "dispatch")
    with pytest.raises(InertDenyListError) as excinfo:
        _check_deny_list_profile_safety(deny)
    assert "dispatch" in str(excinfo.value)
    assert deny[0] in str(excinfo.value)


def test_typed_profile_refuses_a_new_name_only_deny_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.claude_agent import _check_deny_list_profile_safety

    monkeypatch.setenv("PRECIS_MCP_PROFILE", "typed")
    with pytest.raises(InertDenyListError):
        _check_deny_list_profile_safety(["mcp__precis__destroy"])
    # The default profile is ``dispatch``: there a legacy-only list is the
    # inert one, and a new-name list bites.
    monkeypatch.delenv("PRECIS_MCP_PROFILE", raising=False)
    with pytest.raises(InertDenyListError):
        _check_deny_list_profile_safety(["mcp__precis__delete"])
    _check_deny_list_profile_safety(["mcp__precis__create"])


@pytest.mark.parametrize("profile", ["typed", "dispatch"])
def test_unknown_precis_deny_name_is_refused_on_every_profile(
    profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils.claude_agent import _check_deny_list_profile_safety

    monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
    with pytest.raises(InertDenyListError) as excinfo:
        _check_deny_list_profile_safety(["mcp__precis__delet", *_BOTH_GENERATIONS])
    assert "mcp__precis__delet" in str(excinfo.value)


def test_command_profile_refuses_even_a_both_generation_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from precis.utils.claude_agent import _check_deny_list_profile_safety

    monkeypatch.setenv("PRECIS_MCP_PROFILE", "command")
    with pytest.raises(InertDenyListError):
        _check_deny_list_profile_safety(list(_BOTH_GENERATIONS))
    # the profile's own single tool is not inert
    _check_deny_list_profile_safety(["mcp__precis__precis", "WebFetch"])


@pytest.mark.parametrize("profile", ["typed", "dispatch"])
def test_builtin_only_and_empty_deny_lists_pass(
    profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from precis.utils.claude_agent import _check_deny_list_profile_safety

    monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
    _check_deny_list_profile_safety([])
    _check_deny_list_profile_safety(["WebFetch", "Bash", "mcp__other__thing"])


@pytest.mark.parametrize("profile", ["typed", "dispatch"])
def test_every_envelope_deny_list_passes_its_own_profile(
    profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The envelope's own lists must never trip the check they feed."""
    from precis.utils.claude_agent import _check_deny_list_profile_safety
    from precis.workers.envelope import Envelope, disallowed_tools

    monkeypatch.setenv("PRECIS_MCP_PROFILE", profile)
    for write in ("none", "scoped", "full"):
        _check_deny_list_profile_safety(
            list(disallowed_tools(Envelope(write=write, egress="none")))
        )


def test_default_profile_literal_matches_server() -> None:
    """The check reads the ambient profile with the server's default: the
    two literals are held equal, and the default is the dispatch surface."""
    from precis import server
    from precis.utils.claude_agent import _DEFAULT_MCP_PROFILE

    assert server._DEFAULT_MCP_PROFILE == _DEFAULT_MCP_PROFILE == "dispatch"


def test_dispatch_profile_legacy_only_deny_refuses_end_to_end(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_MCP_PROFILE", "dispatch")
    with pytest.raises(InertDenyListError):
        call_claude_agent("do", disallowed_tools=("mcp__precis__delete",))


# ── §13 container executor selection (dark) ────────────────────────


def test_container_executor_off_uses_host_binary(monkeypatch, stub_bin: Path) -> None:
    """Default (PRECIS_AGENT_CONTAINER unset) → the host claude runs directly."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    monkeypatch.delenv("PRECIS_AGENT_CONTAINER", raising=False)
    captured: dict[str, object] = {}

    def _fake(argv, **k):
        captured["argv"] = argv
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    call_claude_agent("do", model="opus")
    argv = captured["argv"]
    assert isinstance(argv, list)
    assert argv[0] == str(stub_bin)  # host binary, not a container


def test_container_executor_on_wraps_in_podman(monkeypatch, stub_bin: Path) -> None:
    """PRECIS_AGENT_CONTAINER=1 → the SAME claude -p runs inside a container; the
    prompt + flags are preserved and the run is synchronous (no -d)."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca
    from precis.workers.executors import agent_container as ac

    monkeypatch.setenv("PRECIS_AGENT_CONTAINER", "1")
    monkeypatch.setenv("PRECIS_CONTAINER_BIN", "podman")  # deterministic bin
    # The selection seam now also gates on the verified-capability probe (§15d);
    # the test host has no real podman/image, so force it capable.
    monkeypatch.setattr(ac, "container_capability_ok", lambda *a, **k: True)
    captured: dict[str, object] = {}

    def _fake(argv, **k):
        captured["argv"] = argv
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    call_claude_agent("the prompt", model="opus")
    argv = captured["argv"]
    assert isinstance(argv, list)
    assert argv[0] == "podman" and "run" in argv
    assert str(stub_bin) not in argv  # host binary dropped
    assert "claude" in argv and argv[-1] == "the prompt"  # command preserved
    assert "-d" not in argv  # synchronous (stdout captured)


def test_container_reinjects_scrubbed_dsn(monkeypatch, stub_bin: Path) -> None:
    """Regression (spruce review retry-storm, 2026-07-19). The worker scrubs
    ``PRECIS_DATABASE_URL`` from ``os.environ`` at boot (``adopt_process_store``), so the container's by-key ``--env PRECIS_DATABASE_URL`` would
    inherit nothing → the entrypoint aborts "PRECIS_DATABASE_URL not set" and
    every agentic pass fails 1. The container path must re-inject the captured
    (adopted) DSN into the subprocess env docker inherits from — by KEY, so the
    secret never enters the argv."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca
    from precis import secrets as _secrets
    from precis.workers.executors import agent_container as ac

    monkeypatch.setenv("PRECIS_AGENT_CONTAINER", "1")
    monkeypatch.setenv("PRECIS_CONTAINER_BIN", "podman")
    monkeypatch.setattr(ac, "container_capability_ok", lambda *a, **k: True)  # §15d
    # Boot-time state: DSN gone from the environ, captured in the secrets module.
    monkeypatch.delenv("PRECIS_DATABASE_URL", raising=False)
    monkeypatch.setattr(_secrets, "_ADOPTED_DSN", "postgresql://ro@h:6432/db")

    captured: dict[str, object] = {}

    def _fake(argv, **k):
        captured["argv"] = argv
        captured["env"] = k.get("env")
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    call_claude_agent("the prompt", model="opus")

    argv = captured["argv"]
    assert isinstance(argv, list)
    assert "--env" in argv and "PRECIS_DATABASE_URL" in argv  # by-key passthrough
    assert "postgresql://ro@h:6432/db" not in argv  # value NEVER in argv
    env = captured["env"]
    assert isinstance(env, dict)
    # …the value IS in the env docker inherits the by-key var from.
    assert env["PRECIS_DATABASE_URL"] == "postgresql://ro@h:6432/db"


def test_container_dsn_password_completed_from_pgpass(
    monkeypatch, stub_bin: Path, tmp_path: Path
) -> None:
    """Regression (plan_tick zombie loop, 2026-08-15). The adopted DSN is
    password-free by design — libpq resolves the password from the host's
    PGPASSFILE at connect time. Inside the container there is no pgpass, so
    handing the bare DSN across meant every in-container ``precis serve``/CLI
    call died ``fe_sendauth: no password supplied`` while the tick itself
    exited "completed". The container branch must complete the password from
    the host pgpass before the DSN crosses the boundary — into the env docker
    inherits the by-key var from, never into argv."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca
    from precis import secrets as _secrets
    from precis.workers.executors import agent_container as ac

    monkeypatch.setenv("PRECIS_AGENT_CONTAINER", "1")
    monkeypatch.setenv("PRECIS_CONTAINER_BIN", "podman")
    monkeypatch.setattr(ac, "container_capability_ok", lambda *a, **k: True)
    monkeypatch.delenv("PRECIS_DATABASE_URL", raising=False)
    monkeypatch.setattr(_secrets, "_ADOPTED_DSN", "postgresql://rw@h:6432/db")
    pgpass = tmp_path / "pgpass"
    pgpass.write_text("h:6432:db:rw:hostpw\n", encoding="utf-8")
    monkeypatch.setenv("PGPASSFILE", str(pgpass))

    captured: dict[str, object] = {}

    def _fake(argv, **k):
        captured["argv"] = argv
        captured["env"] = k.get("env")
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    call_claude_agent("the prompt", model="opus")

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["PRECIS_DATABASE_URL"] == ("postgresql://rw" + ":hostpw@h:6432/db")
    argv = captured["argv"]
    assert isinstance(argv, list)
    assert not any("hostpw" in str(a) for a in argv)  # secret never in argv


def test_model_override(stub_bin: Path) -> None:
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do", model="claude-sonnet-5-5")
    assert "claude-sonnet-5-5" in res.final_text


def test_extra_args_passthrough(stub_bin: Path) -> None:
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do", extra_args=("--custom-flag", "v"))
    assert "--custom-flag" in res.final_text
    assert "v" in res.final_text.split()


# ── env overrides ─────────────────────────────────────────────────


def test_env_model_default_honoured(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_CLAUDE_AGENT_MODEL", "claude-sonnet-5-5")
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do")
    assert "claude-sonnet-5-5" in res.final_text


def test_env_max_usd_default_honoured(
    stub_bin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRECIS_CLAUDE_AGENT_MAX_USD", "5.0")
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            printf '%s\\n' "$@"
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)
    res = call_claude_agent("do")
    assert "5.0" in res.final_text


# ── log_event hook ────────────────────────────────────────────────


class _FakeStore:
    """Minimal store stub recording ``append_event`` calls."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def append_event(
        self,
        ref_id: int,
        *,
        source: str,
        event: str,
        payload: dict | None = None,
        conn=None,
    ) -> None:
        self.events.append(
            {
                "ref_id": ref_id,
                "source": source,
                "event": event,
                "payload": payload,
            }
        )


def test_log_event_writes_on_success(stub_bin: Path) -> None:
    _write_stub(stub_bin, stdout="done", stderr="Cost: $0.05")
    store = _FakeStore()
    call_claude_agent(
        "do",
        log_event=(cast(Store, store), 42, "structural-reviewer"),
    )
    assert len(store.events) == 1
    evt = store.events[0]
    assert evt["ref_id"] == 42
    assert evt["source"] == "structural-reviewer"
    assert evt["event"] == "agent:done"
    assert evt["payload"]["cost_usd"] == 0.05
    assert evt["payload"]["model"]


def test_log_event_swallows_store_errors(stub_bin: Path) -> None:
    """A buggy store mustn't lose the agent's work."""
    _write_stub(stub_bin, stdout="done")

    class _BrokenStore:
        def append_event(self, *a, **kw):
            raise RuntimeError("nope")

    # Should not raise.
    res = call_claude_agent(
        "do",
        log_event=(cast(Store, _BrokenStore()), 42, "src"),
    )
    assert res.final_text.strip() == "done"


# ── pyright-friendly _to_str / _extract_* helpers ────────────────


def test_helpers_handle_bytes_and_none() -> None:
    from precis.utils.claude_agent import _extract_cost_usd, _to_str

    assert _to_str(None) == ""
    assert _to_str(b"hello") == "hello"
    assert _to_str("hello") == "hello"
    assert _extract_cost_usd("") is None
    assert _extract_cost_usd("Cost: $1.23") == 1.23
    assert _extract_cost_usd("nothing relevant here") is None


def test_cost_and_turns_from_stream_json_result_event() -> None:
    """Claude Code 2.1.x emits totals in the trailing ``result`` event
    on stdout (stream-json mode), not stderr."""
    import json

    from precis.utils.claude_agent import (
        _cost_from_stdout_result,
        _turns_from_stdout_result,
    )

    # A realistic two-event tail: an assistant message then the result.
    stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps({"type": "assistant", "content": "hi"}),
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "total_cost_usd": 0.258,
                    "num_turns": 15,
                    "result": "done",
                }
            ),
        ]
    )
    assert _cost_from_stdout_result(stdout) == 0.258
    assert _turns_from_stdout_result(stdout) == 15


def test_cost_and_turns_none_when_no_result_event() -> None:
    from precis.utils.claude_agent import (
        _cost_from_stdout_result,
        _turns_from_stdout_result,
    )

    assert _cost_from_stdout_result("") is None
    assert _cost_from_stdout_result("not json at all") is None
    assert _turns_from_stdout_result("") is None
    assert _turns_from_stdout_result('{"type":"system"}') is None


def test_cost_walks_to_latest_result_event() -> None:
    """If the stream contains multiple ``result`` events (some interim),
    we want the LAST one — the final totals."""
    import json

    from precis.utils.claude_agent import _cost_from_stdout_result

    stdout = "\n".join(
        [
            json.dumps({"type": "result", "total_cost_usd": 0.05, "num_turns": 1}),
            json.dumps({"type": "assistant", "content": "more"}),
            json.dumps({"type": "result", "total_cost_usd": 0.42, "num_turns": 12}),
        ]
    )
    assert _cost_from_stdout_result(stdout) == 0.42


def test_count_tool_use_events_counts_blocks_across_assistants() -> None:
    """Every ``tool_use`` content block across all assistant events counts —
    the review seam's positive evidence that a pass actually acted."""
    import json

    from precis.utils.claude_agent import _count_tool_use_events

    stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "text", "text": "let me search"},
                            {"type": "tool_use", "name": "search", "input": {}},
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "get", "input": {}},
                            {"type": "tool_use", "name": "get", "input": {}},
                        ]
                    },
                }
            ),
            json.dumps({"type": "result", "total_cost_usd": 0.1, "num_turns": 3}),
        ]
    )
    assert _count_tool_use_events(stdout) == 3


def test_count_tool_use_events_zero_and_robust() -> None:
    """A text-only stream counts zero; junk/empty lines never raise."""
    import json

    from precis.utils.claude_agent import _count_tool_use_events

    text_only = "\n".join(
        [
            json.dumps(
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "hi"}]},
                }
            ),
            json.dumps({"type": "result", "total_cost_usd": 0.0, "num_turns": 0}),
        ]
    )
    assert _count_tool_use_events(text_only) == 0
    assert _count_tool_use_events("") == 0
    assert _count_tool_use_events("not json\n{broken") == 0


def test_stream_mcp_server_status_reads_the_init_event() -> None:
    """The ``system``/``init`` event's per-server status is the only place
    the transport says whether the precis MCP server registered — the
    discriminator a tool-starved review pass needs (gr245505)."""
    import json

    from precis.utils.claude_agent import stream_mcp_server_status

    init = {
        "type": "system",
        "subtype": "init",
        "mcp_servers": [
            {"name": "precis", "status": "failed"},
            {"name": "other", "status": "connected"},
        ],
        "tools": ["Read", "mcp__other__ping"],
    }
    stdout = "\n".join(
        [
            json.dumps(init),
            json.dumps({"type": "result", "result": "done", "num_turns": 1}),
        ]
    )
    assert stream_mcp_server_status(stdout) == {
        "precis": "failed",
        "other": "connected",
    }
    # init present but no servers ⇒ the mcp_config never applied: {} not None.
    assert (
        stream_mcp_server_status(json.dumps({"type": "system", "subtype": "init"}))
        == {}
    )
    # No init event at all (text path / stub) ⇒ None, never a false "no servers".
    assert stream_mcp_server_status("plain text\n{broken") is None
    assert stream_mcp_server_status("") is None


def test_stream_init_tools_reads_the_offered_names() -> None:
    """gr463517: ``pending`` at init cannot say whether the first turn was
    offered precis tools; the init event's ``tools`` list can."""
    import json

    from precis.utils.claude_agent import stream_init_tools

    init = {
        "type": "system",
        "subtype": "init",
        "mcp_servers": [{"name": "precis", "status": "pending"}],
        "tools": ["Read", "ToolSearch", "mcp__precis__get"],
    }
    assert stream_init_tools(json.dumps(init)) == [
        "Read",
        "ToolSearch",
        "mcp__precis__get",
    ]
    # An init event without a tools list, or no init event, reports nothing.
    assert stream_init_tools(json.dumps({"type": "system", "subtype": "init"})) is None
    assert stream_init_tools("plain text") is None


def test_stream_usage_reads_trailing_result_event_only() -> None:
    """The trailing ``result`` event's ``usage`` is already a cumulative
    total for the whole run (empirically confirmed), so an earlier
    ``assistant`` event's usage must NOT be added on top — only the
    trailing result event's numbers should surface."""
    import json

    from precis.utils.claude_agent import _stream_usage

    stdout = "\n".join(
        [
            json.dumps({"type": "system", "subtype": "init"}),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [{"type": "text", "text": "partial"}],
                        "usage": {
                            "input_tokens": 999,
                            "output_tokens": 999,
                            "cache_read_input_tokens": 999,
                            "cache_creation_input_tokens": 999,
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "total_cost_usd": 0.29,
                    "num_turns": 1,
                    "result": "hello",
                    "usage": {
                        "input_tokens": 3555,
                        "output_tokens": 4,
                        "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 46653,
                    },
                }
            ),
        ]
    )
    assert _stream_usage(stdout) == {
        "input_tokens": 3555,
        "output_tokens": 4,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 46653,
    }


def test_stream_usage_none_when_no_result_event() -> None:
    """No stream-json result event (text/stub path) → all four ``None``,
    matching ``tool_calls``'s never-a-false-zero discipline."""
    from precis.utils.claude_agent import _stream_usage

    assert _stream_usage("plain text stdout, not json") == {
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_creation_tokens": None,
    }
    assert _stream_usage("") == {
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_creation_tokens": None,
    }


def test_stream_usage_none_when_result_event_has_no_usage() -> None:
    """A result event present but with no ``usage`` key at all → ``None``,
    not ``0`` — an older CLI without token telemetry shouldn't look like a
    definitively-zero-token run."""
    import json

    from precis.utils.claude_agent import _stream_usage

    stdout = json.dumps({"type": "result", "total_cost_usd": 0.1, "num_turns": 1})
    assert _stream_usage(stdout) == {
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_creation_tokens": None,
    }


def test_call_claude_agent_populates_usage_fields(stub_bin: Path) -> None:
    """End-to-end: ``call_claude_agent`` threads the trailing result event's
    ``usage`` dict onto ``AgentResult``'s four token fields."""
    stdout = _stream(
        [
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "hello"}]},
            },
            {
                "type": "result",
                "total_cost_usd": 0.29,
                "num_turns": 1,
                "result": "hello",
                "usage": {
                    "input_tokens": 3555,
                    "output_tokens": 4,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 46653,
                },
            },
        ]
    )
    _write_stream_stub(stub_bin, stdout=stdout)
    res = call_claude_agent("do")
    assert res.input_tokens == 3555
    assert res.output_tokens == 4
    assert res.cache_read_tokens == 0
    assert res.cache_creation_tokens == 46653


def test_call_claude_agent_usage_none_on_text_path(stub_bin: Path) -> None:
    """The text/stub path (no stream-json to parse) leaves all four token
    fields ``None`` — same gate as ``tool_calls``."""
    _write_stub(stub_bin, stdout="plain text reply", stderr="")
    res = call_claude_agent("hi")
    assert res.input_tokens is None
    assert res.output_tokens is None
    assert res.cache_read_tokens is None
    assert res.cache_creation_tokens is None


# Skip the whole module on Windows, where ``shutil.which("bash")``
# may find ``bash.exe`` (Git Bash) but ``#!/usr/bin/env bash``
# shebangs can't be invoked directly via ``subprocess.run`` —
# Windows can't execute POSIX shell scripts as if they were native
# binaries. Same family of failures shows up on CI runners with
# no ``bash`` at all (an Ubuntu image that didn't install it),
# hence the second branch of the OR.
pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="POSIX bash + execute-shebang support required for the stub-binary pattern",
)


# Silence unused-import warning on the os import — kept for future
# env-related tests.
_ = os


def test_stream_final_text_lifts_result_then_falls_back() -> None:
    from precis.utils.claude_agent import stream_final_text

    stream = (
        '{"type":"system","subtype":"init"}\n'
        '{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}\n'
        '{"type":"result","result":"final answer","total_cost_usd":0.01,"num_turns":3}'
    )
    assert stream_final_text(stream) == "final answer"
    # text-format / stub output (no result event) → raw stdout
    assert stream_final_text("plain stub output") == "plain stub output"
    assert stream_final_text("") == ""


# ── §15d/§15h: container selection gate + infra-fallback breaker ───
#
# These patch ``run_claude`` directly (no stub binary), so they exercise the
# selection logic in ``call_claude_agent`` — which run argv is chosen, and how a
# containerized failure is classified — without a real container or claude.


def _ok(stdout: str = "agent ran", stderr: str = ""):
    from types import SimpleNamespace

    return SimpleNamespace(stdout=stdout, stderr=stderr)


class _RunClaudeSeq:
    """A ``run_claude`` stub: applies ``behaviors`` (a result object to return or
    an exception to raise) per successive call, recording each call's argv."""

    def __init__(self, *behaviors) -> None:
        self.calls: list[list[str]] = []
        self._it = iter(behaviors)

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        b = next(self._it)
        if isinstance(b, BaseException):
            raise b
        return b


@pytest.fixture
def _container_selected(monkeypatch):
    """Opt in + force-capable, with hermetic DSN/secrets and an observable latch.

    Returns the list the patched ``trip_container_unhealthy`` appends to, so a
    test can assert whether the infra-health latch was tripped."""
    import precis.utils.claude_agent as ca
    from precis import secrets as _secrets
    from precis.workers.executors import agent_container as ac

    monkeypatch.setenv("PRECIS_AGENT_CONTAINER", "1")
    monkeypatch.setenv("PRECIS_CONTAINER_BIN", "podman")
    monkeypatch.setattr(ac, "container_capability_ok", lambda *a, **k: True)
    monkeypatch.setattr(_secrets, "get_adopted_dsn", lambda: None, raising=False)
    ac.reset_capability_cache()
    trips: list[int] = []
    monkeypatch.setattr(ac, "trip_container_unhealthy", lambda *a, **k: trips.append(1))
    ca._warned_container_incapable = False
    return trips


def test_enabled_and_capable_runs_containerized(monkeypatch, _container_selected):
    import precis.utils.claude_agent as ca

    fake = _RunClaudeSeq(_ok("done"))
    monkeypatch.setattr(ca, "run_claude", fake)
    res = ca.call_claude_agent("do it", model="opus")
    assert isinstance(res, AgentResult)
    argv = fake.calls[0]
    assert argv[0] == "podman" and "run" in argv  # containerized
    assert any("precis-agent" in a for a in argv)  # the agent image
    assert _container_selected == []  # healthy run → no latch trip


def test_enabled_but_incapable_runs_in_proc(monkeypatch):
    import precis.utils.claude_agent as ca
    from precis.workers.executors import agent_container as ac

    monkeypatch.setenv("PRECIS_AGENT_CONTAINER", "1")
    monkeypatch.setattr(ac, "container_capability_ok", lambda *a, **k: False)
    ca._warned_container_incapable = False
    fake = _RunClaudeSeq(_ok("in proc"))
    monkeypatch.setattr(ca, "run_claude", fake)
    res = ca.call_claude_agent("do it", model="opus")
    assert isinstance(res, AgentResult)
    argv = fake.calls[0]
    assert argv[0] == "claude"  # the host claude argv, not `podman run`
    assert not any("precis-agent" in a for a in argv)
    assert "podman" not in argv


def test_container_infra_failure_falls_back_in_proc_and_latches(
    monkeypatch, _container_selected
):
    import precis.utils.claude_agent as ca

    infra = ClaudeAgentError(
        "cannot connect to the Docker daemon",
        stdout="",
        stderr="cannot connect to the Docker daemon at unix:///var/run/docker.sock",
        returncode=125,
    )
    fake = _RunClaudeSeq(infra, _ok("recovered in proc"))
    monkeypatch.setattr(ca, "run_claude", fake)
    res = ca.call_claude_agent("do it", model="opus")
    assert isinstance(res, AgentResult)
    assert "recovered in proc" in res.final_text
    assert fake.calls[0][0] == "podman"  # first: containerized
    assert fake.calls[1][0] == "claude"  # then: in-proc fallback
    assert _container_selected == [1]  # infra failure latched the host unhealthy


def test_container_oom_137_falls_back_not_skipped(monkeypatch, _container_selected):
    import precis.utils.claude_agent as ca

    # Exit 137 (OOM/SIGKILL) is ≥128, which the router's LlmResult.interrupted
    # would read as a signal 'interrupt' and *skip*. The breaker must catch it
    # first as a container-infra failure and fall back in-proc — not skip.
    oom = ClaudeAgentError("exited 137", stdout="", stderr="", returncode=137)
    fake = _RunClaudeSeq(oom, _ok("in proc after OOM"))
    monkeypatch.setattr(ca, "run_claude", fake)
    res = ca.call_claude_agent("do it", model="opus")
    assert "in proc after OOM" in res.final_text
    assert fake.calls[1][0] == "claude"
    assert _container_selected == [1]


def test_container_model_error_still_raises(monkeypatch, _container_selected):
    import precis.utils.claude_agent as ca

    # A claude/model failure INSIDE the container (non-infra: no runtime marker,
    # rc=1, no recoverable-exhaustion stream) must NOT be swallowed by the
    # fallback — it's a real failure the caller needs to see.
    model_err = ClaudeAgentError(
        "exited 1", stdout="", stderr="model overloaded", returncode=1
    )
    fake = _RunClaudeSeq(model_err)
    monkeypatch.setattr(ca, "run_claude", fake)
    with pytest.raises(ClaudeAgentError):
        ca.call_claude_agent("do it", model="opus")
    assert len(fake.calls) == 1  # no in-proc retry
    assert _container_selected == []  # not an infra failure → no latch trip


# ── gr573328: an oversized prompt rides stdin, never argv ─────────────
#
# ``execve`` fails E2BIG on a single argv element over
# ``MAX_ARGV_ITEM_BYTES`` — the quest_tick dossier+frontier prompt crossed
# it and the agent container's entrypoint died on "exec /usr/bin/tini:
# argument list too long". A prompt over the cap must therefore leave argv
# entirely: ``claude -p`` reads the prompt off stdin when no positional is
# given, so the wrapper drops the ``-- <prompt>`` tail and pipes the bytes.

_OVERSIZED = "frontier " * 20000  # ~160KB > MAX_ARGV_ITEM_BYTES


def _run_claude_spy(monkeypatch, *behaviors):
    """``run_claude`` stub recording (argv, kwargs) per call."""

    class _Spy:
        def __init__(self) -> None:
            self.calls: list[tuple[list[str], dict[str, Any]]] = []
            self._it = iter(behaviors)

        def __call__(self, argv, **kw):
            self.calls.append((list(argv), kw))
            b = next(self._it)
            if isinstance(b, BaseException):
                raise b
            return b

    spy = _Spy()
    monkeypatch.setattr("precis.utils.claude_agent.run_claude", spy)
    return spy


def test_oversized_prompt_rides_stdin_not_argv(monkeypatch) -> None:
    """gr573328: a prompt over ``MAX_ARGV_ITEM_BYTES`` can never reach exec
    as an argv element — the argv drops the ``-- <prompt>`` tail and the
    prompt rides ``stdin_data`` instead."""
    import precis.utils.claude_agent as ca
    from precis.utils._claude_subprocess import MAX_ARGV_ITEM_BYTES

    assert len(_OVERSIZED.encode("utf-8")) > MAX_ARGV_ITEM_BYTES
    spy = _run_claude_spy(monkeypatch, _ok("done"))
    res = ca.call_claude_agent(_OVERSIZED, model="opus")

    assert isinstance(res, AgentResult)
    argv, kw = spy.calls[0]
    # The prompt is not an argv element — ``claude -p`` reads it off stdin.
    assert _OVERSIZED not in argv
    assert argv[-1] != "--"
    assert kw["stdin_data"] == _OVERSIZED.encode("utf-8")
    assert kw["stdin_devnull"] is False


def test_ordinary_prompt_stays_on_argv(monkeypatch) -> None:
    """Contrast case: a prompt under the cap keeps the byte-identical
    ``-- <prompt>`` argv tail and a devnull'd stdin — today's shape."""
    import precis.utils.claude_agent as ca

    spy = _run_claude_spy(monkeypatch, _ok("done"))
    res = ca.call_claude_agent("do it", model="opus")

    assert isinstance(res, AgentResult)
    argv, kw = spy.calls[0]
    assert argv[-2:] == ["--", "do it"]
    assert kw["stdin_devnull"] is True
    assert kw["stdin_data"] is None


def test_oversized_prompt_containerizes_interactive(
    monkeypatch, _container_selected
) -> None:
    """The container run of an oversized prompt needs ``docker run -i`` or
    the stdin bytes never reach the container — and the prompt element is
    absent from BOTH the host ``podman run`` argv and the inner ``claude``
    tail (either exec would hit E2BIG otherwise)."""
    import precis.utils.claude_agent as ca

    spy = _run_claude_spy(monkeypatch, _ok("done"))
    res = ca.call_claude_agent(_OVERSIZED, model="opus")

    assert isinstance(res, AgentResult)
    argv, kw = spy.calls[0]
    assert argv[0] == "podman" and "run" in argv  # containerized
    assert "-i" in argv  # stdin forwarded
    assert _OVERSIZED not in argv
    assert kw["stdin_data"] == _OVERSIZED.encode("utf-8")
    assert _container_selected == []  # healthy run → no latch trip


def test_container_argv_too_long_raises_without_fallback_or_latch(
    monkeypatch, _container_selected
) -> None:
    """An argv overflow is a deterministic defect — the identical in-proc
    retry fails identically, so it must NOT burn the in-proc fallback or
    the health latch; the ``argv_too_long`` flag propagates to the router."""
    import precis.utils.claude_agent as ca

    e2big = ClaudeAgentError(
        "claude -p (agent) exited 255: exec /usr/bin/tini: argument list too long",
        stderr="exec /usr/bin/tini: argument list too long",
        returncode=255,
        argv_too_long=True,
    )
    spy = _run_claude_spy(monkeypatch, e2big)
    with pytest.raises(ClaudeAgentError) as exc:
        ca.call_claude_agent("do it", model="opus")
    assert exc.value.argv_too_long is True
    assert len(spy.calls) == 1  # no in-proc retry
    assert _container_selected == []  # not an infra failure → no latch trip


def test_inproc_fallback_of_oversized_prompt_threads_stdin(
    monkeypatch, _container_selected
) -> None:
    """The infra-failure fallback re-runs the SAME call — a prompt that
    rode stdin in the container must ride stdin in-proc too (its argv has
    no positional, so a devnull'd stdin would feed claude an empty prompt)."""
    import precis.utils.claude_agent as ca

    infra = ClaudeAgentError(
        "cannot connect to the Docker daemon",
        stdout="",
        stderr="cannot connect to the Docker daemon at unix:///var/run/docker.sock",
        returncode=125,
    )
    spy = _run_claude_spy(monkeypatch, infra, _ok("recovered in proc"))
    res = ca.call_claude_agent(_OVERSIZED, model="opus")

    assert isinstance(res, AgentResult)
    argv, kw = spy.calls[1]  # the in-proc fallback call
    assert argv[0] == "claude"  # host argv, not `podman run`
    assert _OVERSIZED not in argv
    assert kw["stdin_data"] == _OVERSIZED.encode("utf-8")
    assert _container_selected == [1]  # infra failure latched the host


def test_call_claude_agent_async_oversized_prompt_rides_stdin(
    monkeypatch,
) -> None:
    """The async twin shares ``_resolve_agent_args`` — same rule: an
    oversized prompt leaves argv and arrives as ``stdin_data``."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    seen: list[tuple[list[str], dict[str, Any]]] = []

    async def _spy(argv, **kw):
        seen.append((list(argv), kw))
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude_async", _spy)
    res = asyncio.run(ca.call_claude_agent_async(_OVERSIZED, model="opus"))

    assert isinstance(res, AgentResult)
    argv, kw = seen[0]
    assert _OVERSIZED not in argv
    assert kw["stdin_data"] == _OVERSIZED.encode("utf-8")
    assert kw["stdin_devnull"] is False


# ── §H cycle a: env_base isolation ──────────────────────────────────


def test_env_base_replaces_os_environ(monkeypatch, stub_bin: Path) -> None:
    """``env_base`` given → the subprocess env is built from a COPY of it,
    not ``os.environ`` — a PRECIS_*/PG* var set in the test process must NOT
    leak into the subprocess."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    monkeypatch.setenv("PGPASSWORD", "super-secret")
    monkeypatch.setenv("PRECIS_DATABASE_URL", "postgresql://leaked/db")
    monkeypatch.setenv("SOME_AMBIENT_VAR", "ambient")

    captured: dict[str, object] = {}

    def _fake(argv, **k):
        captured["env"] = k.get("env")
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        bare=True,
        env_base={"HOME": "/home/x", "PATH": "/usr/bin", "ANTHROPIC_API_KEY": "sk-x"},
    )
    env = captured["env"]
    assert isinstance(env, dict)
    assert "PGPASSWORD" not in env
    assert "PRECIS_DATABASE_URL" not in env
    assert "SOME_AMBIENT_VAR" not in env  # os.environ not consulted at all
    assert env["HOME"] == "/home/x"
    assert env["ANTHROPIC_API_KEY"] == "sk-x"


def test_env_base_skips_oauth_bootstrap(monkeypatch, stub_bin: Path) -> None:
    """``env_base`` given → the OAuth-token-file/vault bootstrap is skipped
    (fix_gripe supplies its own auth via ``ANTHROPIC_API_KEY``)."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    called: list[int] = []
    monkeypatch.setattr(
        ca, "ensure_oauth_token", lambda env: called.append(1), raising=False
    )

    def _fake(argv, **k):
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        bare=True,
        env_base={"HOME": "/home/x", "ANTHROPIC_API_KEY": "sk-x"},
    )
    assert called == []  # bootstrap never invoked


def test_env_base_threads_bootstrap_oauth_false_to_run_claude(
    monkeypatch, stub_bin: Path
) -> None:
    """§H cycle a finding 1: ``env_base`` given → ``call_claude_agent`` must
    pass ``bootstrap_oauth=False`` to :func:`run_claude` itself — not just
    skip its OWN bootstrap in ``_prepare_agent_env`` (the gap: ``run_claude``
    used to unconditionally re-inject the real OAuth token regardless of
    that upstream skip). Real ``run_claude`` is exercised at the process
    level in ``tests/test_claude_subprocess.py``; this pins the WIRING
    between the two."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    captured: dict[str, object] = {}

    def _fake(argv, **k):
        captured.update(k)
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        bare=True,
        env_base={"HOME": "/home/x", "ANTHROPIC_API_KEY": "sk-x"},
    )
    assert captured["bootstrap_oauth"] is False


def test_no_env_base_threads_bootstrap_oauth_true_to_run_claude(
    monkeypatch, stub_bin: Path
) -> None:
    """The complement: no ``env_base`` (today's default, inherits
    ``os.environ``) → ``bootstrap_oauth=True`` reaches ``run_claude``."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    captured: dict[str, object] = {}

    def _fake(argv, **k):
        captured.update(k)
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    ca.call_claude_agent("do it", model="opus")
    assert captured["bootstrap_oauth"] is True


def test_env_overlay_still_applies_over_env_base(monkeypatch, stub_bin: Path) -> None:
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    captured: dict[str, Any] = {}

    def _fake(argv, **k):
        captured["env"] = k.get("env")
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        bare=True,
        env_base={"HOME": "/home/x", "ANTHROPIC_API_KEY": "sk-x"},
        env_overlay={"HOME": "/overlaid"},
    )
    env = captured["env"]
    assert env["HOME"] == "/overlaid"


def test_first_turn_waits_for_mcp_servers(monkeypatch, stub_bin: Path) -> None:
    """gr245505: the spawned CLI gets ``CLAUDE_CODE_MCP_STARTUP_WAIT_MS`` so a
    single-turn pass doesn't finish while ``precis`` is still ``pending``; an
    explicit value from the caller's env wins."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca

    captured: dict[str, Any] = {}

    def _fake(argv, **k):
        captured["env"] = k.get("env")
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    monkeypatch.delenv("CLAUDE_CODE_MCP_STARTUP_WAIT_MS", raising=False)
    ca.call_claude_agent("do it", model="opus")
    assert captured["env"]["CLAUDE_CODE_MCP_STARTUP_WAIT_MS"] == ca.MCP_STARTUP_WAIT_MS

    ca.call_claude_agent(
        "do it",
        model="opus",
        bare=True,
        env_base={"ANTHROPIC_API_KEY": "sk-x", "CLAUDE_CODE_MCP_STARTUP_WAIT_MS": "5"},
    )
    assert captured["env"]["CLAUDE_CODE_MCP_STARTUP_WAIT_MS"] == "5"


def test_dsn_not_reinjected_when_env_base_given(monkeypatch, _container_selected):
    """The container branch's adopted-DSN fallback is only consulted when the
    caller did NOT ask for env isolation — an ``env_base`` caller (fix_gripe)
    gets no DSN re-injected even though ``get_adopted_dsn`` would return one,
    and the value never appears in the container's env or argv."""
    import precis.utils.claude_agent as ca
    from precis import secrets as _secrets

    monkeypatch.setattr(_secrets, "get_adopted_dsn", lambda: "postgresql://ro@h/db")
    fake = _RunClaudeSeq(_ok("done"))
    monkeypatch.setattr(ca, "run_claude", fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        bare=True,
        env_base={"HOME": "/home/x", "ANTHROPIC_API_KEY": "sk-x"},
    )
    argv = fake.calls[0]
    assert "postgresql://ro@h/db" not in " ".join(argv)


def test_bare_container_requests_api_key_not_oauth(monkeypatch, _container_selected):
    """``bare=True`` + containerized → the container's secret-by-key channel
    asks for ANTHROPIC_API_KEY (matches env_base's actual auth), not
    CLAUDE_CODE_OAUTH_TOKEN (which an env_base caller never carries)."""
    import precis.utils.claude_agent as ca

    fake = _RunClaudeSeq(_ok("done"))
    monkeypatch.setattr(ca, "run_claude", fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        bare=True,
        env_base={"HOME": "/home/x", "ANTHROPIC_API_KEY": "sk-x"},
    )
    argv = fake.calls[0]
    assert "ANTHROPIC_API_KEY" in argv
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in argv


def test_container_forwards_run_context_allowlist_only(
    monkeypatch, _container_selected
):
    """gr537773: the overlay reaches only the host-side ``docker run`` client,
    so its allowlisted run-context keys are re-emitted as ``--env K=V`` for the
    container's ``precis serve``. A secret in the overlay never crosses, and an
    overlay can't override the values the envelope pins (deny verbs, role)."""
    import precis.utils.claude_agent as ca
    from precis.workers.envelope import DENY_VERBS_ENV, Envelope

    fake = _RunClaudeSeq(_ok("done"))
    monkeypatch.setattr(ca, "run_claude", fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        envelope=Envelope(write="none"),
        env_overlay={
            "PRECIS_CURRENT_AGENTLOG": "123",
            "PRECIS_CURRENT_MODEL": "sonnet",
            "PRECIS_KINDS_DISABLED": "draft",
            "PRECIS_CURRENT_SOURCE": "dream",
            "CLAUDE_CODE_OAUTH_TOKEN": "tok-secret",
            "PRECIS_WORKSPACE": "/host/only/path",
            DENY_VERBS_ENV: "none",
            "PRECIS_MCP_DB_ROLE": "agent_rw",
        },
    )
    argv = fake.calls[0]
    envs = [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]
    for pair in (
        "PRECIS_CURRENT_AGENTLOG=123",
        "PRECIS_CURRENT_MODEL=sonnet",
        "PRECIS_KINDS_DISABLED=draft",
        "PRECIS_CURRENT_SOURCE=dream",
    ):
        assert pair in envs
    assert "tok-secret" not in " ".join(argv)
    assert not any(e.startswith("PRECIS_WORKSPACE") for e in envs)
    # The envelope's pinned values, not the overlay's, each appear exactly once.
    assert [e for e in envs if e.startswith(f"{DENY_VERBS_ENV}=")] == [
        f"{DENY_VERBS_ENV}=put,edit,delete,tag,link"
    ]
    assert [e for e in envs if e.startswith("PRECIS_MCP_DB_ROLE=")] == [
        "PRECIS_MCP_DB_ROLE=agent_ro"
    ]


# ── §H cycle a: mounts/workdir threaded through the container branch ───


def test_mounts_and_workdir_threaded_when_containerized(
    monkeypatch, tmp_path, _container_selected
):
    import precis.utils.claude_agent as ca
    from precis.workers.executors.agent_container import Mount

    fake = _RunClaudeSeq(_ok("done"))
    monkeypatch.setattr(ca, "run_claude", fake)
    ca.call_claude_agent(
        "do it",
        model="opus",
        mounts=(Mount(host_path=str(tmp_path), container_path=str(tmp_path)),),
        workdir=str(tmp_path),
    )
    argv = fake.calls[0]
    assert f"{tmp_path}:{tmp_path}" in argv
    assert argv[argv.index("-w") + 1] == str(tmp_path)


def test_mounts_ignored_in_proc(monkeypatch, stub_bin: Path, tmp_path) -> None:
    """Mounts/workdir are container-only params — the in-process path (no
    container selected) ignores them; there's nothing to validate/mount."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca
    from precis.workers.executors.agent_container import Mount

    monkeypatch.delenv("PRECIS_AGENT_CONTAINER", raising=False)
    captured: dict[str, Any] = {}

    def _fake(argv, **k):
        captured["argv"] = argv
        return SimpleNamespace(stdout="done", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    # A mount pointing at a path that doesn't exist would raise if it were
    # ever validated — proving it's genuinely unused on this path.
    bogus = Mount(host_path=str(tmp_path / "nope"), container_path="/work")
    ca.call_claude_agent("do it", model="opus", mounts=(bogus,), workdir="/work")
    argv = captured["argv"]
    assert argv[0] == str(stub_bin)


# ── §H cycle a: require_container fail-closed matrix ────────────────


def test_require_container_false_default_falls_back_when_incapable(
    monkeypatch,
) -> None:
    """Default (require_container=False) — unchanged behavior: incapable host
    runs in-process, no raise."""
    from types import SimpleNamespace

    import precis.utils.claude_agent as ca
    from precis.workers.executors import agent_container as ac

    monkeypatch.setenv("PRECIS_AGENT_CONTAINER", "1")
    monkeypatch.setattr(ac, "container_capability_ok", lambda *a, **k: False)
    ca._warned_container_incapable = False

    def _fake(argv, **k):
        return SimpleNamespace(stdout="in proc", stderr="")

    monkeypatch.setattr(ca, "run_claude", _fake)
    res = ca.call_claude_agent("do it", model="opus", require_container=False)
    assert "in proc" in res.final_text


def test_require_container_true_raises_when_disabled(monkeypatch) -> None:
    """PRECIS_AGENT_CONTAINER off entirely + require_container=True → refuse
    (never silently run unsandboxed in-proc)."""
    import precis.utils.claude_agent as ca

    monkeypatch.delenv("PRECIS_AGENT_CONTAINER", raising=False)
    called: list[int] = []
    monkeypatch.setattr(
        ca, "run_claude", lambda *a, **k: called.append(1), raising=True
    )
    with pytest.raises(ca.ContainerRequiredError):
        ca.call_claude_agent("do it", model="opus", require_container=True)
    assert called == []  # never even attempted a run


def test_require_container_true_raises_when_probe_fails(monkeypatch) -> None:
    """Opted in but the capability probe fails + require_container=True →
    refuse rather than silently degrading to in-proc."""
    import precis.utils.claude_agent as ca
    from precis.workers.executors import agent_container as ac

    monkeypatch.setenv("PRECIS_AGENT_CONTAINER", "1")
    monkeypatch.setattr(ac, "container_capability_ok", lambda *a, **k: False)
    ca._warned_container_incapable = False
    called: list[int] = []
    monkeypatch.setattr(
        ca, "run_claude", lambda *a, **k: called.append(1), raising=True
    )
    with pytest.raises(ca.ContainerRequiredError):
        ca.call_claude_agent("do it", model="opus", require_container=True)
    assert called == []


def test_require_container_true_succeeds_when_capable(monkeypatch, _container_selected):
    """Container available + require_container=True → runs containerized,
    no raise (a containerized run needs no ack)."""
    import precis.utils.claude_agent as ca

    fake = _RunClaudeSeq(_ok("containerized"))
    monkeypatch.setattr(ca, "run_claude", fake)
    res = ca.call_claude_agent("do it", model="opus", require_container=True)
    assert "containerized" in res.final_text
    assert fake.calls[0][0] == "podman"


def test_require_container_true_raises_on_infra_failure_no_fallback(
    monkeypatch, _container_selected
):
    """A containerized run selected, then an infra failure mid-run +
    require_container=True → refuse the in-process fallback entirely (the
    latch still trips, but no second call is attempted)."""
    import precis.utils.claude_agent as ca

    infra = ClaudeAgentError(
        "cannot connect to the Docker daemon",
        stdout="",
        stderr="cannot connect to the Docker daemon at unix:///var/run/docker.sock",
        returncode=125,
    )
    fake = _RunClaudeSeq(infra)
    monkeypatch.setattr(ca, "run_claude", fake)
    with pytest.raises(ca.ContainerRequiredError):
        ca.call_claude_agent("do it", model="opus", require_container=True)
    assert len(fake.calls) == 1  # no in-proc retry attempted
    assert _container_selected == [1]  # latch still trips (real infra failure)


# ── call_claude_agent_async: streaming twin (router-migration Phase 2) ─
#
# No ``pytest-asyncio`` in this repo yet; ``asyncio.run()`` inside a plain
# sync test is the lightest way to drive the coroutine without adding a new
# test-time dependency.


def test_call_claude_agent_async_streams_events_in_order(stub_bin: Path) -> None:
    """``on_event`` fires once per stream-json JSON line, in arrival order."""
    events: list[dict] = [
        {"type": "system", "subtype": "init"},
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "result",
            "subtype": "success",
            "total_cost_usd": 0.05,
            "num_turns": 2,
            "result": "hi",
        },
    ]
    _write_stream_stub(stub_bin, stdout=_stream(events))
    seen: list[dict] = []

    async def on_event(evt: dict) -> None:
        seen.append(evt)

    res = asyncio.run(call_claude_agent_async("do", on_event=on_event))

    assert seen == events
    assert isinstance(res, AgentResult)
    assert res.final_text == "hi"
    assert res.cost_usd == 0.05
    assert res.turns_used == 2


def test_call_claude_agent_async_matches_sync_result(stub_bin: Path) -> None:
    """Same stdout ⇒ the async path's ``AgentResult`` matches the sync path's
    (every field except ``duration_s``, which is wall-clock and non-
    deterministic between two separate invocations)."""
    events: list[dict] = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "sync me"}]},
        },
        {
            "type": "result",
            "total_cost_usd": 0.12,
            "num_turns": 4,
            "result": "sync me",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_input_tokens": 1,
                "cache_creation_input_tokens": 2,
            },
        },
    ]
    _write_stream_stub(stub_bin, stdout=_stream(events))

    sync_res = call_claude_agent("do")
    async_res = asyncio.run(call_claude_agent_async("do"))

    assert async_res.final_text == sync_res.final_text
    assert async_res.cost_usd == sync_res.cost_usd
    assert async_res.turns_used == sync_res.turns_used
    assert async_res.tool_calls == sync_res.tool_calls
    assert async_res.raw_stdout == sync_res.raw_stdout
    assert async_res.terminal_reason == sync_res.terminal_reason
    assert async_res.input_tokens == sync_res.input_tokens
    assert async_res.output_tokens == sync_res.output_tokens
    assert async_res.cache_read_tokens == sync_res.cache_read_tokens
    assert async_res.cache_creation_tokens == sync_res.cache_creation_tokens


def test_call_claude_agent_async_without_on_event(stub_bin: Path) -> None:
    """Omitting ``on_event`` still returns a valid, complete result."""
    _write_stub(stub_bin, stdout="plain reply", stderr="Cost: $0.02")

    res = asyncio.run(call_claude_agent_async("hi"))

    assert isinstance(res, AgentResult)
    assert res.final_text.strip() == "plain reply"
    assert res.cost_usd == 0.02


def test_call_claude_agent_async_nonzero_exit_raises(stub_bin: Path) -> None:
    """Same exception contract as the sync path: exit code + stderr surface
    on the raised ``ClaudeAgentError``."""
    _write_stub(stub_bin, stdout="partial", stderr="boom: async failure", exit_code=2)

    with pytest.raises(ClaudeAgentError) as exc_info:
        asyncio.run(call_claude_agent_async("do"))

    err = exc_info.value
    assert err.returncode == 2
    assert "boom" in err.stderr
    assert err.stdout.strip() == "partial"


def test_call_claude_agent_async_timeout_raises(stub_bin: Path) -> None:
    """Same timeout exception contract as the sync path."""
    stub_bin.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env bash
            sleep 5
            """
        ),
        encoding="utf-8",
    )
    stub_bin.chmod(stub_bin.stat().st_mode | stat.S_IXUSR)

    with pytest.raises(ClaudeAgentError, match="timed out"):
        asyncio.run(call_claude_agent_async("do", timeout_s=0.5))


# ── "Not logged in" guard is structural, not a substring search ──────────
# The banner is plain text printed BEFORE the agent loop; a run that saw it
# never made a tool call. Matching the phrase anywhere in the stream failed
# every doctor_tick from 2026-09-10 (its tool results quote alerts/gripes
# that say "not logged in") while the token served every other run
# (gr335305 misread that as token expiry).


def test_not_logged_in_banner_raises(stub_bin: Path) -> None:
    _write_stream_stub(stub_bin, stdout="Not logged in · Please run /login\n")
    with pytest.raises(ClaudeAgentError, match="not logged in"):
        call_claude_agent("do")


def test_not_logged_in_phrase_inside_tool_result_does_not_raise(
    stub_bin: Path,
) -> None:
    """A doctor-shaped run: a tool RESULT quotes a gripe titled with the
    phrase, the agent then answers and the stream ends with a result event.
    That is a successful run, not a logged-out one."""
    stdout = _stream(
        [
            {"type": "system", "subtype": "init"},
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "mcp__precis__search", "input": {}}
                    ]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "content": "gr335305: claude -p returned but is "
                            "Not logged in. Please run /login — token expiry?",
                        }
                    ]
                },
            },
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "report filed"}]},
            },
            {
                "type": "result",
                "total_cost_usd": 0.31,
                "num_turns": 4,
                "result": "report filed",
            },
        ]
    )
    _write_stream_stub(stub_bin, stdout=stdout)
    res = call_claude_agent("do")
    assert res.final_text == "report filed"
    assert res.tool_calls == 1


def test_not_logged_in_banner_with_result_event_but_no_tool_calls_raises(
    stub_bin: Path,
) -> None:
    """Banner present and zero tool calls: still logged out, even if a CLI
    version tacks a result event onto the end."""
    stdout = "Not logged in · Please run /login\n" + _stream(
        [{"type": "result", "total_cost_usd": 0, "num_turns": 0, "result": ""}]
    )
    _write_stream_stub(stub_bin, stdout=stdout)
    with pytest.raises(ClaudeAgentError, match="not logged in"):
        call_claude_agent("do")


def test_compact_stream_transcript_strips_duplicates() -> None:
    """gr504491: the persisted stream drops ``tool_use_result`` duplicate
    fields and ``control_response`` lines; everything else survives."""
    import json

    events = [
        {"type": "system", "subtype": "init", "tools": ["Read"]},
        {
            "type": "control_response",
            "response": {"subtype": "success", "request_id": "mcp-status-1"},
        },
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": "big result",
                    }
                ],
            },
            "tool_use_result": {"dup": "of the result above"},
        },
        {"type": "result", "subtype": "success", "result": "done"},
    ]
    stream = "\n".join(json.dumps(e) for e in events)
    out = compact_stream_transcript(stream)
    assert "control_response" not in out
    assert "tool_use_result" not in out
    # The result-of-record inside message.content survives.
    parsed = [json.loads(l) for l in out.splitlines() if l.strip()]
    assert len(parsed) == 4
    user = parsed[2]
    assert user["message"]["content"][0]["content"] == "big result"
    # Non-stream (text/stub) input passes through verbatim.
    assert compact_stream_transcript("plain text\nnot json") == ("plain text\nnot json")
    assert compact_stream_transcript("") == ""


# ── gr552866: final text is an allowlist — never the raw turn ─────────
#
# A turn that dispatched a backgrounded Agent (or otherwise ended on a
# tool call) used to fall back to the raw stdout stream — every
# ``tool_use`` input, ``tool_result`` payload and task-notice line — as
# the "reply" whenever the result event's ``result`` field was unusable.
# That stream is what reached Discord verbatim (``result_from_agent`` →
# ``LlmResult.text`` → the reply body). The fix: only the turn's own
# final text blocks may surface; internal events never do.


def _bg_dispatch_stream(*, closing_text: str | None) -> str:
    """The stream-json a background-agent dispatch turn emits.

    Mirrors the real shape: the dispatch is an assistant ``tool_use``
    block, the launch ack returns as a user ``tool_result``, the task's
    own internal turns stream through tagged ``parent_tool_use_id``,
    lifecycle surfaces as ``system`` subtypes, and a turn that ended on
    the dispatch carries ``result: null`` in the terminal event.
    """
    main_content: list[dict[str, Any]] = [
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
    if closing_text is not None:
        main_content.insert(0, {"type": "text", "text": closing_text})
    return _stream(
        [
            {"type": "system", "subtype": "init", "session_id": "sess-bg"},
            {"type": "assistant", "message": {"content": main_content}},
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
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": None,
                "total_cost_usd": 0.05,
                "num_turns": 2,
            },
        ]
    )


def test_bg_dispatch_turn_with_no_text_yields_no_raw_stream(stub_bin: Path) -> None:
    """gr552866 repro: a turn that ended on the background dispatch
    (``result`` null, no main-turn text) must reply empty — never the
    raw JSON turn's tool blocks."""
    _write_stream_stub(stub_bin, stdout=_bg_dispatch_stream(closing_text=None))
    res = call_claude_agent("do")
    assert res.final_text == ""
    for marker in (
        '"type"',
        "tool_use",
        "tool_result",
        "INTERNAL-DISPATCH-BRIEF",
        "INTERNAL-LAUNCH-ACK",
        "INTERNAL-AGENT-PROSE",
        "INTERNAL-QUERY",
        "INTERNAL-TOOL-RESULT",
    ):
        assert marker not in res.final_text


def test_bg_dispatch_turn_yields_only_main_turn_text(stub_bin: Path) -> None:
    """… and when the turn DID write closing text, the reply is exactly
    that — the sidechain's own assistant text (a ``parent_tool_use_id``
    event, streamed after the closing message) must not win the
    last-assistant-text walk either."""
    _write_stream_stub(
        stub_bin, stdout=_bg_dispatch_stream(closing_text="Research is running.")
    )
    res = call_claude_agent("do")
    assert res.final_text == "Research is running."


def test_stream_final_text_no_result_event_never_returns_raw_stream() -> None:
    """``stream_final_text``'s raw-stdout fallback is for non-stream
    output only — a truncated stream yields its last safe text, else ""."""
    from precis.utils.claude_agent import stream_final_text

    stream = _stream(
        [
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
        ]
    )
    assert stream_final_text(stream) == ""
    # A partial stream keeps its safe text — but never the sidechain's.
    stream = _stream(
        [
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "partial"}]},
            },
            {
                "type": "assistant",
                "parent_tool_use_id": "toolu_bg",
                "message": {"content": [{"type": "text", "text": "INTERNAL"}]},
            },
        ]
    )
    assert stream_final_text(stream) == "partial"


def test_stream_final_text_result_block_list_yields_only_text() -> None:
    """A ``result`` field that arrives as content blocks yields its text
    blocks only — ``tool_use``/``tool_result`` blocks are not the reply."""
    from precis.utils.claude_agent import stream_final_text

    stream = _stream(
        [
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
                ],
            }
        ]
    )
    assert stream_final_text(stream) == "Done."
