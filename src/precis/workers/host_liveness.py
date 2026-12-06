"""Host silence uses both heartbeat and continuous-daemon observations.

A quiet executor lane alone cannot prove a host dead. Keep the heartbeat
and daemon windows shared with the queue's dead-node recovery policy.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from precis.workers.nursery import (
    DEAD_WORKER_SILENCE_MIN,
    WORKER_CONTINUOUS_PROCESSES,
)

if TYPE_CHECKING:
    from precis.store import Store


def silent_hosts(store: Store, hosts: Sequence[str]) -> set[str]:
    """Return hosts with no heartbeat in 3 minutes and no recent daemon line."""
    if not hosts:
        return set()
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT candidate.host
              FROM unnest(%(hosts)s::text[]) AS candidate(host)
             WHERE NOT EXISTS (
                   SELECT 1 FROM host_heartbeat hh
                    WHERE hh.host = candidate.host
                      AND hh.ts > now() - interval '3 minutes'
               )
               AND NOT EXISTS (
                   SELECT 1 FROM worker_logs wl
                    WHERE wl.host = candidate.host
                      AND wl.process = ANY(%(processes)s)
                      AND wl.ts > now() - make_interval(mins => %(silence)s)
               )
            """,
            {
                "hosts": list(hosts),
                "processes": list(WORKER_CONTINUOUS_PROCESSES),
                "silence": DEAD_WORKER_SILENCE_MIN,
            },
        ).fetchall()
    return {str(row[0]) for row in rows}
