"""Unit tests for vendor commands and their reply parsing."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from precis.flow.host import LocalHost, Ran
from precis.flow.vendors import RETRY_S, answer, installed, read_reply, session_argv

NOW = datetime(2026, 1, 2, 3, 4, 5)
OUTCOMES = {"DONE", "AGAIN"}


def test_session_argv_claude_writable() -> None:
    assert session_argv("claude", "opus", "high", writable=True) == [
        "claude",
        "-p",
        "--model",
        "opus",
        "--output-format",
        "json",
        "--permission-mode",
        "bypassPermissions",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
    ]


def test_session_argv_claude_read_only_ignores_effort() -> None:
    argv = session_argv("claude", "opus", "high", writable=False)
    assert argv[-2:] == ["--tools", "Read,Grep,Glob"]
    assert "high" not in argv


def test_session_argv_codex_without_effort() -> None:
    assert session_argv("codex", "gpt-5", None, writable=True) == [
        "codex",
        "exec",
        "-m",
        "gpt-5",
        "--sandbox",
        "danger-full-access",
        "--skip-git-repo-check",
        "-",
    ]


def test_session_argv_codex_with_effort_read_only() -> None:
    argv = session_argv("codex", "gpt-5", "low", writable=False)
    assert argv[-3:] == ["-c", 'model_reasoning_effort="low"', "-"]
    assert "--sandbox" in argv


def test_session_argv_unknown_provider() -> None:
    with pytest.raises(ValueError, match="unknown provider"):
        session_argv("other", "model", None, writable=True)


def _error_reply(provider: str, ran: Ran) -> tuple[str, datetime]:
    reply = read_reply(provider, ran, NOW)
    assert reply.text is None
    assert reply.retry_at == NOW + timedelta(seconds=RETRY_S)
    assert reply.error is not None
    assert len(reply.error) <= 300
    assert reply.retry_at is not None
    return reply.error, reply.retry_at


def test_read_reply_claude_success() -> None:
    out = json.dumps({"result": "finished", "is_error": False})
    reply = read_reply("claude", Ran(0, out, ""), NOW)
    assert reply.text == "finished"
    assert reply.error is None
    assert reply.retry_at is None


@pytest.mark.parametrize(
    "ran, expected",
    [
        (Ran(1, json.dumps({"result": "vendor refused"}), "stderr"), "vendor refused"),
        (Ran(0, "not json", "bad end\n"), "bad end"),
        (Ran(0, json.dumps({"result": "refusal", "is_error": True}), ""), "refusal"),
        (Ran(0, json.dumps({"result": ""}), "empty"), "empty"),
        (Ran(0, json.dumps({"result": None}), ""), "no output"),
        (Ran(0, "[]", ""), "no output"),
    ],
)
def test_read_reply_claude_errors(ran: Ran, expected: str) -> None:
    error, _ = _error_reply("claude", ran)
    assert error == expected


def test_read_reply_timeout() -> None:
    for provider in ("claude", "codex"):
        error, retry_at = _error_reply(provider, Ran(None, "", "bad", "timeout"))
        assert error == "timeout"
        assert retry_at == NOW + timedelta(seconds=900)


def test_read_reply_codex_success() -> None:
    reply = read_reply("codex", Ran(0, "  answer text\n", ""), NOW)
    assert reply.text == "answer text"
    assert reply.error is None


@pytest.mark.parametrize(
    "ran, expected",
    [
        (Ran(1, "stdout detail", "stderr detail\n"), "stderr detail"),
        (Ran(1, "stdout detail\n", ""), "stdout detail"),
        (Ran(0, " \n", ""), "empty reply"),
    ],
)
def test_read_reply_codex_errors(ran: Ran, expected: str) -> None:
    error, _ = _error_reply("codex", ran)
    assert error == expected


def test_read_reply_error_is_at_most_300_characters() -> None:
    error, _ = _error_reply("codex", Ran(1, "", "x" * 350))
    assert error == "x" * 300


def test_answer_one_object_alone() -> None:
    obj = {"outcome": "DONE", "summary": "ready"}
    assert answer(json.dumps(obj), OUTCOMES) == obj


def test_answer_one_object_with_prose_around_it() -> None:
    obj = {"outcome": "DONE", "summary": "ready"}
    assert answer(f"Before.\n{json.dumps(obj)}\nAfter.", OUTCOMES) == obj


def test_answer_object_in_fenced_block_counts() -> None:
    obj = {"outcome": "AGAIN", "summary": "more"}
    assert answer(f"```json\n{json.dumps(obj)}\n```", OUTCOMES) == obj


def test_answer_none_without_an_object() -> None:
    assert answer("plain prose", OUTCOMES) is None


def test_answer_two_allowed_objects_is_no_answer() -> None:
    one = json.dumps({"outcome": "DONE"})
    two = json.dumps({"outcome": "AGAIN"})
    assert answer(f"{one}\n{two}", OUTCOMES) is None


def test_answer_outcome_must_be_allowed() -> None:
    assert answer(json.dumps({"outcome": "OTHER"}), OUTCOMES) is None


def test_answer_ignores_an_object_without_an_outcome() -> None:
    obj = {"outcome": "DONE"}
    text = json.dumps({"note": "metadata"}) + "\n" + json.dumps(obj)
    assert answer(text, OUTCOMES) == obj


def test_answer_nested_outcome_is_not_counted_twice() -> None:
    obj = {"outcome": "DONE", "note": {"outcome": "AGAIN"}}
    assert answer(json.dumps(obj), OUTCOMES) == obj


def test_answer_skips_braces_that_are_not_json() -> None:
    obj = {"outcome": "DONE"}
    assert answer("Use {this notation}. " + json.dumps(obj), OUTCOMES) == obj


def _home(tmp_path: Path, logins: dict[str, object]) -> LocalHost:
    """A local host whose home holds both programs and the given login files."""
    host = LocalHost()
    host.home = tmp_path
    (tmp_path / ".local/bin").mkdir(parents=True)
    for provider in ("claude", "codex"):
        program = tmp_path / ".local/bin" / provider
        program.write_text("#!/bin/sh\n", encoding="utf-8")
        program.chmod(0o755)
    for path, content in logins.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(content), encoding="utf-8")
    return host


CLAUDE_LOGIN = ".claude/.credentials.json"
CODEX_LOGIN = ".codex/auth.json"


def test_installed_needs_the_program_and_a_login_with_a_token(tmp_path: Path) -> None:
    host = _home(
        tmp_path,
        {
            CLAUDE_LOGIN: {"claudeAiOauth": {"accessToken": "", "refreshToken": "r"}},
            CODEX_LOGIN: {"tokens": {"access_token": "a"}},
        },
    )
    assert installed(host) == frozenset({"claude", "codex"})
    (tmp_path / ".local/bin/codex").unlink()
    assert installed(host) == frozenset({"claude"})


def test_a_login_file_with_empty_tokens_is_no_login(tmp_path: Path) -> None:
    host = _home(
        tmp_path,
        {
            CLAUDE_LOGIN: {"claudeAiOauth": {"accessToken": "", "refreshToken": ""}},
            CODEX_LOGIN: {"OPENAI_API_KEY": "k", "tokens": None},
        },
    )
    assert installed(host) == frozenset({"codex"})


def test_a_missing_or_broken_login_file_is_no_login(tmp_path: Path) -> None:
    host = _home(tmp_path, {})
    (tmp_path / ".codex").mkdir()
    (tmp_path / CODEX_LOGIN).write_text("not json", encoding="utf-8")
    assert installed(host) == frozenset()
