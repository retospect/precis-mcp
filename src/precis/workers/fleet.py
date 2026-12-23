"""One worker snapshot for the operator's MCP, browser and command line.

Use the assignment stamp to exclude unrelated heartbeats such as build
clients. Keep silent workers visible, but never offer their last slot.
"""

from __future__ import annotations

from dataclasses import dataclass

from psycopg import Connection

from precis.errors import BadInput
from precis.workers.nursery import HOST_DARK_SILENCE_MIN


@dataclass(frozen=True)
class Worker:
    host: str
    age_s: int
    version: str
    services: tuple[str, ...]
    model: str
    capacity: int
    free: int
    paused: bool

    @property
    def online(self) -> bool:
        return self.age_s < HOST_DARK_SILENCE_MIN * 60

    @property
    def status(self) -> str:
        if not self.online:
            return "Stale"
        if "llm_task" not in self.services:
            return "Other services" if self.services else "Heartbeat only"
        if self.paused:
            return "Paused"
        if not self.model or not self.capacity:
            return "Model unavailable"
        return "Ready" if self.free else "Busy"

    @property
    def offered(self) -> bool:
        return self.status in {"Ready", "Busy"}


def snapshot(conn: Connection) -> tuple[Worker, ...]:
    """Mirror reserve and exact-host priority overrides in one statement."""
    rows = conn.execute(
        """
        SELECT h.host, floor(extract(epoch FROM now()-h.ts)),
               h.meta->>'worker_version', h.meta->'worker_assignment',
               h.meta->>'llm_task_model', s.capacity, s.free,
               EXISTS (SELECT 1 FROM service_config c
                       WHERE c.service='reserve' AND c.host IN (h.host, '*')
                         AND c.expires_at > now())
               OR EXISTS (
                 SELECT 1 FROM (
                   SELECT DISTINCT ON (c.service) c.prio
                   FROM service_config c
                   WHERE c.service IN ('job_inproc','llm_task')
                     AND c.host IN (h.host,'*')
                   ORDER BY c.service, (c.host=h.host) DESC
                 ) effective WHERE effective.prio <= 0
               )
        FROM host_heartbeat h LEFT JOIN resource_slots s
          ON h.host=s.host AND s.resource='llm_task'
        WHERE h.meta->>'retired' IS DISTINCT FROM 'true'
          AND jsonb_typeof(h.meta->'worker_assignment')='array'
        ORDER BY h.host
        """
    ).fetchall()
    return tuple(
        Worker(
            host,
            max(0, int(age)),
            version or "",
            tuple(services),
            model or "",
            max(0, capacity or 0),
            max(0, min(free or 0, capacity or 0)),
            paused,
        )
        for host, age, version, services, model, capacity, free, paused in rows
    )


def require_offer(conn: Connection, target: str | None) -> None:
    if not any(w.offered and (not target or w.host == target) for w in snapshot(conn)):
        raise BadInput(
            "No eligible LLM worker",
            next='check job/get id="/workers", omit target_node or retry after recovery',
        )


def report(conn: Connection) -> str:
    lines = []
    for w in snapshot(conn):
        slots = f"{w.free}/{w.capacity} free" if w.offered else "no offer"
        lines.append(
            f"{w.host} · {w.status} · {w.age_s}s ago · {w.version} · "
            f"{', '.join(w.services) or 'heartbeat'} · {w.model or '—'} · {slots}"
        )
    return "\n".join(lines) or "No worker assignments reported."
