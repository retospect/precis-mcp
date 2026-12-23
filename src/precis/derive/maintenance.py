"""Queue depth governs how many background workers run in each pool.

The scheduler calls top_up and enqueues its result in one transaction every
15 minutes. A worker checks its 12 minute budget before every five minute
lease. Claims commit separately from model calls and completed artifacts.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any

from mcp_dispatch_pg import Pool
from psycopg import Connection

from precis import jobrun
from precis.derive import loop
from precis.embedder import Embedder
from precis.workers.executors._context import DispatchContext
from precis.workers.job_types import JobTypeSpec

log = logging.getLogger(__name__)
MAX_CONCURRENT = 5
PROBE = 200
WALL = timedelta(minutes=12)
POOLS = {"derive_vector": ("vector", "summary_vector"), "derive_summary": ("summary",)}


def top_up(conn: Connection[Any]) -> dict[str, int]:
    """Counts to enqueue under this transaction's advisory locks."""
    from precis.docstore.core import clear_short, due_work

    clear_short(conn, PROBE)
    needed = {}
    for job, artifacts in POOLS.items():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (job,))
        size = due_work(conn, artifacts, PROBE)
        target = 0 if not size else 1 if size < PROBE else MAX_CONCURRENT
        active = (
            conn.execute(
                "SELECT 1 FROM job.run WHERE state IN ('queued','running') AND job_type=%s LIMIT %s",
                (job, MAX_CONCURRENT),
            ).fetchall()
            if target
            else []
        )
        needed[job] = max(0, target - len(active))
    return needed


def consume(
    pool: Pool,
    job: str,
    started: datetime,
    *,
    alive: Callable[[], bool],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    backend: Callable[[], Embedder] = loop.configured_embedder,
) -> int:
    """Drain in round-robin batches. Keep one embedding model per worker."""
    until = started + WALL
    batch = 100 if job == "derive_vector" else 10
    count = 0
    embed = None
    stop = Event()
    while not stop.is_set():
        claimed = 0
        for artifact in POOLS[job]:
            if stop.is_set() or until - clock() < loop.LEASE or not alive():
                return count
            if job == "derive_vector" and embed is None:
                embed = backend()
            if until - clock() < loop.LEASE:
                return count
            round_counts = loop.drain_once(
                pool,
                artifacts=(artifact,),
                batch=batch,
                lease=loop.LEASE,
                stop=stop,
                expired=lambda: clock() >= until,
                embed=embed,
            )
            claimed += round_counts[artifact]["claimed"]
            count += round_counts[artifact]["ok"]
        if not claimed:
            break
    return count


def _dispatch(ctx: DispatchContext, spec: JobTypeSpec) -> None:
    from precis.workers import claim_holds, run_state
    from precis.workers.executors._common import CANCELLED, SUCCEEDED

    with ctx.store.pool.connection() as conn:
        row = jobrun.get(conn, ctx.ref_id)
    if row is None or row.claimed_at is None or not ctx.store.dsn:
        raise RuntimeError(
            "Derivation requires a claimed run and configured Content database"
        )

    def alive() -> bool:
        return not ctx.is_cancel_requested() and (
            ctx.renew_lease is None or ctx.renew_lease()
        )

    with Pool(ctx.store.dsn, process=f"derive-{ctx.ref_id}") as pool:
        count = consume(pool, spec.name, row.claimed_at, alive=alive)
    if not run_state.finish(
        ctx.store,
        ctx.ref_id,
        CANCELLED if ctx.is_cancel_requested() else SUCCEEDED,
        summary=f"Stored {count} artifacts",
        grant=claim_holds.captured(ctx.meta),
    ):
        log.warning("Derive worker no longer holds run %d", ctx.ref_id)


def _spec(name: str) -> JobTypeSpec:
    return JobTypeSpec(
        name=name,
        params_schema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        compatible_executors=frozenset({"job_inproc"}),
        requires=frozenset(),
        description="Drain due derived artifacts within the worker budget.",
        dispatch=_dispatch,
    )


def derive_summary() -> JobTypeSpec:
    return _spec("derive_summary")


def derive_vector() -> JobTypeSpec:
    return _spec("derive_vector")
