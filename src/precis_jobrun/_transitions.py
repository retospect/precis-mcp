"""State transitions for one locked queue attempt."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection

from ._sql import _HOLDER, _grant, _json, _scalar
from ._types import Claim


@dataclass(frozen=True, slots=True, kw_only=True)
class Completion:
    """The terminal state, message and measured footprint."""

    state: str
    error: str | None = None
    summary: str | None = None
    footprint: Any = None


def finish(
    connection: Connection[Any], run: int, h: Claim, request: Completion
) -> bool:
    """Finish a held run, retaining claimant identity and its reservation."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.finish(%s, {_HOLDER}, %s::bigint, %s, %s, %s, %s)",
            (
                run,
                *_grant(run, h),
                request.state,
                request.error,
                request.summary,
                _json(request.footprint),
            ),
        )
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Output:
    """A result document and its destination."""

    type: str
    actor: str
    title: str | None = None
    text: str | None = None
    data: Any = None
    under: int | None = None


def result(
    connection: Connection[Any], run: int, h: Claim, request: Output
) -> int | None:
    """Write a result under a live thing while retaining the run's row lock."""
    value = _scalar(
        connection,
        f"SELECT job.result(%s, {_HOLDER}, %s::bigint, %s, %s, %s, %s, %s, %s)",
        (
            run,
            *_grant(run, h),
            request.type,
            request.actor,
            request.title,
            request.text,
            _json(request.data),
            request.under,
        ),
    )
    return None if value is None else int(value)


@dataclass(frozen=True, slots=True, kw_only=True)
class Wait:
    """A waiting state and the condition for returning to service."""

    state: str
    wake: Any = None
    due_at: datetime | None = None


def wait(connection: Connection[Any], run: int, h: Claim, request: Wait) -> bool:
    """Park a running run in a waiting state and release its holder and lease."""
    return bool(
        _scalar(
            connection,
            f"SELECT job.wait(%s, {_HOLDER}, %s::bigint, %s, %s, %s)",
            (run, *_grant(run, h), request.state, _json(request.wake), request.due_at),
        )
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Closure:
    """Expected state, requested terminal state and operator override."""

    state: str
    error: str | None = None
    expect: list[str] | None = None
    force: bool = False


def close(connection: Connection[Any], run: int, request: Closure) -> bool:
    """Close nonterminal work subject to the expected state and lease checks."""
    return bool(
        _scalar(
            connection,
            "SELECT job.close(%s, %s, %s, %s, %s)",
            (run, request.state, request.error, request.expect, request.force),
        )
    )
