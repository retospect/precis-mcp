"""The vendor programs and the replies they leave behind."""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from precis.flow.host import Host, Ran

PROVIDERS: tuple[str, ...] = ("claude", "codex")
RETRY_S = 900


@dataclass(frozen=True, slots=True)
class Reply:
    """One session's final message, or the vendor error that replaced it."""

    text: str | None
    error: str | None = None
    retry_at: datetime | None = None


def session_argv(
    provider: str, model: str, effort: str | None, *, writable: bool
) -> list[str]:
    """The command of one non-interactive session reading its prompt on stdin."""
    if provider == "claude":
        argv = [
            "claude",
            "-p",
            "--model",
            model,
            "--output-format",
            "json",
            "--permission-mode",
            "bypassPermissions",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
        ]
        if not writable:
            argv += ["--tools", "Read,Grep,Glob"]
        return argv
    if provider == "codex":
        argv = [
            "codex",
            "exec",
            "-m",
            model,
            "--sandbox",
            "danger-full-access",
            "--skip-git-repo-check",
        ]
        if effort is not None:
            argv += ["-c", f'model_reasoning_effort="{effort}"']
        return [*argv, "-"]
    raise ValueError(f"unknown provider {provider!r}")


def _tail(text: str) -> str:
    return text.strip()[-300:]


def _failure(error: str, now: datetime) -> Reply:
    return Reply(None, error[:300], now + timedelta(seconds=RETRY_S))


def _claude_reply(ran: Ran, now: datetime) -> Reply:
    obj: Any = None
    try:
        obj = json.loads(ran.out)
    except json.JSONDecodeError:
        pass
    result = obj.get("result") if isinstance(obj, dict) else None
    failed = (
        ran.rc != 0
        or not isinstance(obj, dict)
        or obj.get("is_error") is True
        or not isinstance(result, str)
        or result == ""
    )
    if failed:
        detail = result if isinstance(result, str) and result else _tail(ran.err)
        return _failure(detail or "no output", now)
    return Reply(result)


def _codex_reply(ran: Ran, now: datetime) -> Reply:
    if ran.rc != 0:
        return _failure(_tail(ran.err) or _tail(ran.out) or "no output", now)
    text = ran.out.strip()
    if not text:
        return _failure("empty reply", now)
    return Reply(text)


def read_reply(provider: str, ran: Ran, now: datetime) -> Reply:
    """Read one finished vendor process into a reply or a vendor error."""
    if ran.stopped == "timeout":
        return _failure("timeout", now)
    if provider == "claude":
        return _claude_reply(ran, now)
    if provider == "codex":
        return _codex_reply(ran, now)
    raise ValueError(f"unknown provider {provider!r}")


def answer(text: str, outcomes: Collection[str]) -> dict[str, Any] | None:
    """The one top-level JSON object carrying an allowed outcome, if exactly one."""
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    index = 0
    while True:
        index = text.find("{", index)
        if index < 0:
            break
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index += 1
            continue
        if (
            isinstance(value, dict)
            and isinstance(value.get("outcome"), str)
            and value["outcome"] in outcomes
        ):
            found.append(value)
        index = end
    return found[0] if len(found) == 1 else None


#: Per provider: the login file below the home, the section inside it and
#: the keys of which one must hold a value.
_LOGINS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "claude": (
        ".claude/.credentials.json",
        "claudeAiOauth",
        ("accessToken", "refreshToken"),
    ),
    "codex": (
        ".codex/auth.json",
        "tokens",
        ("access_token", "refresh_token", "OPENAI_API_KEY"),
    ),
}

_HAS_LOGIN = """\
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        data = json.load(handle)
except (OSError, ValueError):
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
places = [data, data.get(sys.argv[2])]
keys = sys.argv[3:]
found = any(isinstance(p, dict) and p.get(k) for p in places for k in keys)
sys.exit(0 if found else 1)
"""


def installed(host: Host) -> frozenset[str]:
    """The providers with a program and a stored login for the sessions' account.

    A program that finds its login dead leaves the file in place with empty
    tokens, so the tokens are looked at, not the file.
    """
    ready = set()
    for provider in PROVIDERS:
        path, section, keys = _LOGINS[provider]
        program = host.home / ".local/bin" / provider
        binary = host.run(["test", "-x", str(program)], cwd=host.home, timeout_s=10)
        if binary.rc != 0:
            continue
        login = host.run(
            ["python3", "-c", _HAS_LOGIN, str(host.home / path), section, *keys],
            cwd=host.home,
            timeout_s=10,
        )
        if login.rc == 0:
            ready.add(provider)
    return frozenset(ready)
