"""Capture application metadata and forward the shared worker operations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from psycopg import Connection

from precis import jobrun
from precis_worker.grants import (
    authorized,
    current,
    intact,
    renew,
    take_renewable,
    takeover,
    valid_grant,
)
from precis_worker.holds import attach, readable, refund, unreadable, verified

__all__ = [
    "attach",
    "authorized",
    "can_refund_expired",
    "captured",
    "current",
    "detached_handle",
    "intact",
    "metadata",
    "readable",
    "refund",
    "renew",
    "take_renewable",
    "takeover",
    "target_node",
    "unreadable",
    "valid_grant",
    "verified",
]


class _DispatchMeta(dict[str, Any]):
    """Keep the worker's grant and route outside the job's input."""

    __slots__ = ("_grant", "_target_host")

    def __init__(self, fields: dict[str, Any], run: jobrun.Run):
        super().__init__(fields)
        self._grant = (
            run.claim if run.claim_generation and run.claimed_by is not None else None
        )
        self._target_host = run.target_host

    @property
    def grant(self) -> jobrun.Claim | None:
        return self._grant

    @property
    def target_host(self) -> str | None:
        return self._target_host


def metadata(run: jobrun.Run) -> dict[str, Any]:
    """Capture a grant only at the worker's take or poll boundary."""
    from precis import jobapi

    return _DispatchMeta(jobapi.run_meta(run), run)


def target_node(meta: Mapping[str, Any]) -> str | None:
    """Native workers route on the column. Legacy jobs keep their params pin."""
    if isinstance(meta, _DispatchMeta):
        return meta.target_host
    return (meta.get("params") or {}).get("target_node")


def captured(meta: Mapping[str, Any]) -> jobrun.Claim | None:
    """An ordinary metadata key cannot name a grant."""
    return meta.grant if isinstance(meta, _DispatchMeta) else None


def detached_handle(run: jobrun.Run) -> str | None:
    """Identify a recorded session or container that only needs observation."""
    key = {"claude_docker": "container", "devin_api": "devin_session_id"}.get(
        run.executor
    )
    if key and isinstance(run.data, Mapping) and run.data.get(key):
        return key
    return None


def can_refund_expired(connection: Connection[Any], number: int) -> bool:
    """Hold the run through the refund. An uncertain launch keeps its budget."""
    run = jobrun.try_hold(connection, number)
    return (
        run is not None
        and not run.launch_outstanding
        and isinstance(run.reserved, Mapping)
        and "hold_ids" in run.reserved
        and verified(connection, run)
    )
