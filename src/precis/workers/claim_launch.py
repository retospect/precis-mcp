"""Spend one already charged claim at the detached process boundary."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from precis import jobapi, jobrun
from precis.workers import claim_budget, claim_holds, run_state
from precis.workers.admission import Footprint, Refused, local_host


def _fits(run: jobrun.Run, footprint: Footprint) -> bool:
    """Check all floors without taking a second reservation."""
    if footprint.off_host or not isinstance(run.reserved, dict):
        return False
    need = claim_budget.declared({"footprint_req": asdict(footprint)})
    slots = run.reserved.get("slots")
    return (
        bool(run.reserved.get("hold_ids"))
        and isinstance(slots, dict)
        and need is not None
        and bool(need)
        and all(slots.get(k, 0) >= n for k, n in need.items())
    )


def _attempt(run: jobrun.Run, host: str, meta: Mapping[str, Any]) -> str:
    fields = run.data or {}
    attempt = fields.get("submit_attempt")
    if (
        run.state != "running"
        or run.handle_open
        or run.target_host not in (None, host)
        or host != local_host()
        or fields.get("submit_host") != host
        or not isinstance(attempt, str)
        or not attempt
        or fields.get("submit_started_at") is None
        or fields.get("spawn_attempt") == attempt
        or any(
            meta.get(k) != fields[k]
            for k in ("submit_attempt", "submit_started_at", "submit_host")
        )
    ):
        raise Refused("No fresh local submit intent for this launch")
    return attempt


def _held_run(conn: Any, number: int) -> jobrun.Run:
    """Lock the launch run and require inputs the claim can verify."""
    run = jobrun.hold(conn, number)
    if run is None:
        raise Refused("The launch job no longer exists")
    if run.missing_launch_data or not claim_budget.valid_inputs(run):
        raise Refused("Cannot verify the launch inputs")
    return run


def begin(
    store: Any,
    host: str,
    footprint: Footprint,
    number: int | None,
    meta: Mapping[str, Any] | None,
) -> bool:
    """Commit a single use of the intent. Only unstructured jobs admit at spawn.

    Read the persisted run even if a caller lost the metadata. A missing grant
    must never turn a charged run into a new independent admission.
    """
    if not jobapi.on_run() or number is None:
        if meta is not None:
            raise Refused("A claim launch needs a native job id")
        return False
    if not getattr(store, "pool", None):
        raise Refused("Cannot verify the claim without its store")
    with store.pool.connection() as conn, conn.transaction():
        run = _held_run(conn, number)
        if not isinstance((run.data or {}).get("footprint_req"), Mapping) and not (
            isinstance(run.reserved, Mapping) and "hold_ids" in run.reserved
        ):
            if meta is not None:
                raise Refused("The launch job has no structured reservation")
            return False
        grant = claim_holds.captured(meta) if meta is not None else None
        if meta is None or grant is None or grant.holder.host != host:
            raise Refused("The local dispatch grant is missing")
        attempt = _attempt(run, host, meta)
        if not _fits(run, footprint) or not claim_holds.current(
            conn, number, run_state.proof(grant)
        ):
            raise Refused("This launch exceeds its budget or lost its claim")
        if not jobrun.data_put(conn, number, {"spawn_attempt": attempt}):
            raise Refused("Could not record the launch")
        return True


def failed_start(store: Any, number: int, meta: Mapping[str, Any]) -> None:
    """Only a failed Popen proves that the consumed launch created no child."""
    grant = claim_holds.captured(meta)
    if grant is None:
        return
    with store.pool.connection() as conn, conn.transaction():
        if not claim_holds.current(conn, number, run_state.proof(grant)):
            return
        run = jobrun.get(conn, number)
        if run is None or run.handle_open:
            return
        fields = run.data or {}
        attempt = meta.get("submit_attempt")
        if (
            attempt
            and fields.get("submit_attempt") == fields.get("spawn_attempt") == attempt
        ):
            jobrun.data_put(conn, number, {"spawn_failed": attempt})
