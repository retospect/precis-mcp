"""Bindings for scalar functions, queue rows and captured claim identity."""

from __future__ import annotations

from typing import Any, TypeGuard

from mcp_dispatch_pg import Holder
from psycopg import Connection
from psycopg.types.json import Jsonb

from ._rows import _RUN_COLUMNS, decode
from ._types import Claim, Run
from .slots import valid_label

_HOLDER = "ROW(%s, %s, %s)::core.holder"


def _json(value: Any) -> Jsonb | None:
    return None if value is None else Jsonb(value)


def _holder(h: Holder) -> tuple[str, str, str]:
    return h.host, h.process, h.boot


def _number(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def valid_claim(h: object) -> TypeGuard[Claim]:
    """Check the wire shape only. PostgreSQL decides whether this claim is live."""
    return (
        isinstance(h, Claim)
        and _number(h.run)
        and _number(h.generation)
        and isinstance(h.holder, Holder)
        and all(valid_label(value) for value in _holder(h.holder))
    )


def _grant(run: int, h: Claim) -> tuple[str, str, str, int]:
    if not isinstance(h, Claim):
        raise TypeError("Pass the complete claim captured at take")
    if not _number(run) or not valid_claim(h):
        raise ValueError(
            "A claim needs a run, a positive generation and a complete holder"
        )
    # job._owns rejects zero. Never ask for a different run's current generation.
    return (*_holder(h.holder), h.generation if h.run == run else 0)


def owns(connection: Connection[Any], run: int, h: Claim) -> bool:
    """Lock a fresh grant before writing worker metadata or effects."""
    return bool(
        _scalar(
            connection,
            f"SELECT job._owns(%s, {_HOLDER}, %s::bigint)",
            (run, *_grant(run, h)),
        )
    )


def _scalar(connection: Connection[Any], query: str, values: tuple[Any, ...]) -> Any:
    row = connection.execute(query, values).fetchone()
    assert row is not None
    return row[0]


def _runs(connection: Connection[Any], call: str, values: tuple[Any, ...]) -> list[Run]:
    rows = connection.execute(
        f"SELECT {_RUN_COLUMNS} FROM {call} AS r WHERE r.id IS NOT NULL", values
    ).fetchall()
    return decode(rows)
