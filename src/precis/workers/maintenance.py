"""An explicitly assigned service queues due work. It executes no sessions."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from precis_load.availability import OWNED_BILLING, evaluate_availability

from precis import jobapi, jobrun
from precis.content import daily
from precis.derive.maintenance import top_up
from precis.flow import engine, garden, workflow
from precis.load import overlay_store
from precis.utils.llm.accounts import list_pools
from precis.workers.runner import BatchResult, RefPass

INTERVAL_S = 900


def enqueue(conn: Any, *, background: bool) -> int:
    count = 0
    for name, n in top_up(conn).items():
        for _ in range(n):
            _, created = jobrun.put(
                conn,
                name,
                "job_inproc",
                jobapi.WORKER_ACTOR,
                prio=8,
                thing=False,
                data={
                    "work_class": "background",
                    "timeout_s": 900,
                    "footprint_req": dict(engine.FOOTPRINT),
                },
            )
            count += int(created)
    if background:
        notes = garden.candidates(conn)
        if notes:
            _, created = workflow.queue(
                conn, notes[0]["id"], "memory_garden", {"notes": notes}
            )
            count += int(created)
        for td in daily.triage_candidates(conn):
            _, created = workflow.queue(conn, td, "triage", {})
            count += int(created)
    return count


def scheduled(store: Any) -> RefPass:
    due = 0.0

    def _maintenance_pass(batch_size: int) -> BatchResult:
        nonlocal due
        del batch_size
        now = time.monotonic()
        count = 0
        if now >= due:
            pools = list_pools(store)
            with store.tx() as conn:
                report = evaluate_availability(
                    overlay_store.read_overlay(conn),
                    pools,
                    datetime.now(UTC),
                    billing=OWNED_BILLING,
                    groups=("exec", "code", "plan"),
                    sort="pick",
                )
                count = enqueue(
                    conn,
                    background=any(
                        r.admitted_by_class["background"] for r in report.rows
                    ),
                )
            due = now + INTERVAL_S
        return BatchResult(handler="maintenance", claimed=count, ok=count, failed=0)

    return _maintenance_pass
