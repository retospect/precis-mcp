"""Host load: each host's latest heartbeat (load, memory used, slices running)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg
from precis_load.source import HostRow, HostsBlock

from precis.load.serving import STALE_S, num

__all__ = ["HostRow", "HostsBlock", "read"]


def read(store: Any | None, now: datetime) -> HostsBlock:
    """Never raises: a missing database or a failed read is the ``note``.
    Hosts marked retired (``meta.retired``) are left out."""
    if store is None:
        return HostsBlock((), "no database")
    try:
        beats = store.recent_heartbeats()
    except (psycopg.Error, OSError, ValueError) as exc:
        return HostsBlock((), f"read failed ({type(exc).__name__})")
    except TypeError as exc:
        return HostsBlock((), f"malformed heartbeat metadata ({type(exc).__name__})")
    rows = []
    for hb in beats:
        meta = hb.meta if isinstance(hb.meta, dict) else {}
        if meta.get("retired"):
            continue
        age = max(0.0, (now - hb.ts).total_seconds())
        rows.append(
            HostRow(
                hb.host,
                num(hb.load1),
                num(hb.load5),
                num(meta.get("mem_used_pct")),
                num(meta.get("slices_running")),
                age,
                age > STALE_S,
            )
        )
    if not rows:
        return HostsBlock((), "no host has reported a heartbeat")
    return HostsBlock(tuple(rows))
