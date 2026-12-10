"""Local inference: the newest serving-gauge beat per host.

Reads ``host_heartbeat_log`` (the SGLang ``/metrics`` scrape that
``workers.serving_metrics`` writes each heartbeat): running and queued
requests and KV-cache fill. Rate and queue wait are not stored yet.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg

#: A beat older than this is not live (heartbeats run about once a minute).
STALE_S = 300

_SQL = (
    "SELECT DISTINCT ON (host) host, ts, serving_running, serving_queued, "
    "serving_kv_usage FROM host_heartbeat_log "
    "WHERE serving_running IS NOT NULL ORDER BY host, ts DESC"
)


@dataclass(frozen=True, slots=True)
class ServingRow:
    host: str
    running: float | None
    queued: float | None
    kv_usage: float | None
    age_s: float
    stale: bool


@dataclass(frozen=True, slots=True)
class ServingBlock:
    rows: tuple[ServingRow, ...]
    note: str | None = None


def read(store: Any | None, now: datetime) -> ServingBlock:
    """Never raises: a missing database or a failed read is the ``note``."""
    if store is None:
        return ServingBlock((), "no database")
    try:
        with store.pool.connection() as conn:
            found = conn.execute(_SQL).fetchall()
    except (psycopg.Error, OSError, ValueError) as exc:
        return ServingBlock((), f"read failed ({type(exc).__name__})")
    rows = []
    for host, ts, running, queued, kv in found:
        age = max(0.0, (now - ts).total_seconds())
        rows.append(
            ServingRow(
                str(host),
                num(running),
                num(queued),
                num(kv),
                age,
                age > STALE_S,
            )
        )
    if not rows:
        return ServingBlock((), "no host reports serving metrics")
    return ServingBlock(tuple(rows))


def num(value: object) -> float | None:
    """A finite number as float; booleans, NaN, infinity, overflowing
    integers and everything else are ``None``, so a bad gauge never reaches
    the render or the JSON."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None
