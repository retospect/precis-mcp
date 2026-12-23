"""Callers of job reads import from here.

PRECIS_JOB_RUN selects job.run when set to "1"; unset or empty uses jobrows.
"""

import os
from collections.abc import Mapping, Sequence
from typing import Any

from psycopg import Connection

from precis import jobrun
from precis.jobrows import names as jobrows_names
from precis.jobrun import LIVE, TERMINAL, By, Count, Event, Footprint, Order, Run, Where

WORKER_ACTOR = "worker"
RUN_COLUMN_KEYS: Mapping[str, str] = {
    "retry_of": "retry",
    "job_type": "put",
    "executor": "put",
    "params": "put",
    "requires": "put",
    "origin": "put",
    "idem_key": "put",
    "reserved": "take or unreserve",
    "deadline": "put",
    "error": "finish or close",
    "footprint": "finish",
    "reclaims": "take",
    "started_at": "take",
    "finished_at": "finish or close",
    # Execution lane is scratch data. The queue's fair-share axis is share_key.
    "score": "put",
    "wake_when": "wait",
    "wake_deadline": "wait",
    "lease_host": "take or renew",
    "lease_process": "take or renew",
    "lease_boot_id": "take or renew",
    "last_claimed_at": "take or renew",
    "lease_until": "take or renew",
    "lease_code": "take or renew",
    "compute_handle": "handle_set",
    "compute_handle_released": "handle_close",
}


#: Parts of the switch-on path that still give a stand-in answer which changes
#: who is claimed, each mapped to what replaces it. The switch refuses to
#: turn on while one is open; an entry leaves when its replacement lands.
SWITCH_BLOCKERS: dict[str, str] = {}


def on_run() -> bool:
    """Select the run implementation, refusing ambiguous configuration."""
    value = os.environ.get("PRECIS_JOB_RUN", "")
    if value not in ("", "1"):
        raise ValueError('PRECIS_JOB_RUN accepts only "1" or "" (or unset)')
    if value == "1" and SWITCH_BLOCKERS:
        raise RuntimeError(
            "PRECIS_JOB_RUN=1 is refused while these parts give a stand-in "
            f"answer: {', '.join(sorted(SWITCH_BLOCKERS))}"
        )
    return value == "1"


def resolve_wall_seconds(params: dict[str, Any]) -> Any:
    """Read the wall-clock budget: ``params.resources.wall_seconds``
    (nested — matches ssh_node/coordinator/quest.compute/precis_pathway).
    Returns whatever was stored (unvalidated type) or ``None``. Migration
    0147 backfilled every job row still carrying the legacy flat
    ``params.wall_seconds`` into this nested shape, so the read-both shim
    this function used to be is retired (vocab-compaction Stage C).
    """
    resources = params.get("resources")
    if isinstance(resources, dict):
        return resources.get("wall_seconds")
    return None


def effective_wall_seconds(meta: dict[str, Any]) -> Any:
    """Include run extensions while keeping the submitted params immutable.

    Callers select this reader for job.run metadata, whose scratch data is
    projected at the top level. An absent or invalid budget stays absent or
    invalid; extending a deadline alone does not invent a wall budget.
    """
    wall = resolve_wall_seconds(meta.get("params") or {})
    if isinstance(wall, (int, float)) and not isinstance(wall, bool):
        return wall + (meta.get("extended_s") or 0)
    return wall


def run_meta(run: Run) -> dict[str, Any]:
    """Rebuild executor metadata from the run's columns and scratch data.

    The columns checked at admission take precedence over scratch data.
    A finished run also gets ``wall_s``, derived as the old completion stamp
    wrote it: seconds from first start to finish, rounded to 0.1, and 0.0
    for a run that never started.
    """
    meta = {
        **(run.data or {}),
        "job_type": run.job_type,
        "executor": run.executor,
        "params": run.params,
        "idem_key": run.idem_key,
        "origin": run.origin,
        "requires": run.requires,
    }
    # Worker transcripts belong to the authorized task log. They are never
    # execution options, even when the same attempt is reclaimed.
    meta.pop("task_log", None)
    if run.finished_at is not None:
        wall = (
            0.0
            if run.started_at is None
            else max(0.0, (run.finished_at - run.started_at).total_seconds())
        )
        meta["wall_s"] = round(wall, 1)
    return meta


def get(connection: Connection[Any], run: int) -> Run | None:
    """Read a job through the selected implementation."""
    if on_run():
        return jobrun.get(connection, run)
    return jobrows_names.get(connection, run)


def hold(connection: Connection[Any], run: int) -> Run | None:
    """Read and lock a job until transaction end."""
    if on_run():
        return jobrun.hold(connection, run)
    return jobrows_names.hold(connection, run)


def try_hold(connection: Connection[Any], run: int) -> Run | None:
    """Read and lock a job, skipping a conflicting lock."""
    if on_run():
        return jobrun.try_hold(connection, run)
    return jobrows_names.try_hold(connection, run)


def runs(
    connection: Connection[Any],
    where: Where,
    *,
    order: Order = "newest",
    limit: int | None = None,
) -> list[Run]:
    """List matching jobs in the requested order."""
    if on_run():
        return jobrun.runs(connection, where, order=order, limit=limit)
    return jobrows_names.runs(connection, where, order=order, limit=limit)


def pick(connection: Connection[Any], where: Where, *, limit: int) -> list[Run]:
    """Lock matching jobs, skipping conflicting locks."""
    if on_run():
        return jobrun.pick(connection, where, limit=limit)
    return jobrows_names.pick(connection, where, limit=limit)


def count(
    connection: Connection[Any], where: Where, *, by: Sequence[By] = ()
) -> list[Count]:
    """Count matching jobs by the requested keys."""
    if on_run():
        return jobrun.count(connection, where, by=by)
    return jobrows_names.count(connection, where, by=by)


def history(
    connection: Connection[Any],
    runs: Sequence[int],
    *,
    names: Sequence[str] | None = None,
    newest: int | None = None,
) -> list[Event]:
    """Read named events oldest first."""
    if on_run():
        return jobrun.history(connection, runs, names=names, newest=newest)
    return jobrows_names.history(connection, runs, names=names, newest=newest)


def footprints(
    connection: Connection[Any], job_type: str | None = None
) -> list[Footprint]:
    """Read retained job footprint observations."""
    if on_run():
        return jobrun.footprints(connection, job_type)
    return jobrows_names.footprints(connection, job_type)


__all__ = [
    "LIVE",
    "RUN_COLUMN_KEYS",
    "TERMINAL",
    "WORKER_ACTOR",
    "By",
    "Count",
    "Event",
    "Footprint",
    "Order",
    "Run",
    "Where",
    "count",
    "footprints",
    "get",
    "history",
    "hold",
    "on_run",
    "pick",
    "run_meta",
    "runs",
    "try_hold",
]
