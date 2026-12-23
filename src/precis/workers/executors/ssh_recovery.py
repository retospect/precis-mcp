"""Reconcile a charged local launch whose submitter never saved a handle.

Inspect an interrupted claim with the plugin's read-only reconcile hook.
Only a proven non-launch may release the debit. An unknown result keeps
the same intent and is examined again on the next watch pass.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from precis import jobapi, jobrun
from precis.workers import claim_holds, compute_launch, run_state, state_runs
from precis.workers.executors import ssh_node
from precis.workers.job_types import JobTypeSpec, Reconcile
from precis.workers.services import watched_jobs

if TYPE_CHECKING:
    from precis.store import Store

log = logging.getLogger(__name__)


def pending(run: jobrun.Run) -> bool:
    """Only native claims with an unresolved launch need this watch path."""
    data = run.data
    return (
        run.state in {"running", "cancel_requested"}
        and isinstance(data, dict)
        and not run.missing_launch_data
        and not run.handle_open
        and bool(data.get("submit_attempt"))
        and data.get("submit_host") == run.target_host
        and isinstance(run.reserved, dict)
        and bool(run.reserved.get("hold_ids"))
    )


def _watch(conn: Any, number: int, node: str) -> jobrun.Run | None:
    run = jobrun.try_hold(conn, number)
    if run is None or run.target_host != node or not pending(run):
        return None
    held = ssh_node._watch_grant(conn, run)
    if held is None:
        return None
    attempt = held.data["submit_attempt"]
    if held.data.get("submit_interrupted") != attempt:
        if held.claim_generation == run.claim_generation:
            # The original submit may still be inside the plugin.
            return None
        if not jobrun.data_put(conn, number, {"submit_interrupted": attempt}):
            raise RuntimeError("Could not record interrupted launch")
    lease = timedelta(seconds=ssh_node._lease_seconds(ssh_node._run_meta(held)))
    if not claim_holds.renew(conn, number, held.claim, lease):
        return None
    return jobrun.get(conn, number)


def _observe(
    store: Store, held: jobrun.Run, spec: JobTypeSpec | None, meta: dict[str, Any]
) -> Reconcile | None:
    if meta.get("spawn_failed") == meta["submit_attempt"]:
        return Reconcile(launched=False)
    if spec is None or spec.reconcile is None:
        return None
    ctx = ssh_node._build_dispatch_context(
        store, held.id, meta.get("title") or held.job_type, meta
    )
    with compute_launch.watch_only(True, meta.get("deadline")):
        return spec.reconcile(replace(ctx, watch_only=True))


def _no_launch(conn: Any, run: jobrun.Run) -> bool:
    """A proved absence returns to the ordinary queue or completes a cancel."""
    if not jobrun.data_put(
        conn,
        run.id,
        {
            "submit_attempt": None,
            "submit_started_at": None,
            "submit_host": None,
            "submit_interrupted": None,
            "spawn_attempt": None,
            "spawn_failed": None,
        },
    ):
        return False
    if run.state == "cancel_requested":
        return state_runs.finish(conn, run.id, run.claim, "cancelled") is not None
    return state_runs.give_back(conn, run.id, run.claim)


def _recover_one(store: Store, number: int, node: str) -> None:
    with store.pool.connection() as conn:
        held = _watch(conn, number, node)
    if held is None:
        return
    spec = ssh_node.get_job_type(held.job_type)
    meta = ssh_node._run_meta(held)
    answer = _observe(store, held, spec, meta)
    if not isinstance(answer, Reconcile):
        return
    with store.pool.connection() as conn:
        fresh = jobrun.hold(conn, number)
        if (
            fresh is None
            or not pending(fresh)
            or fresh.data["submit_attempt"] != held.data["submit_attempt"]
            or not claim_holds.current(conn, number, run_state.proof(held.claim))
        ):
            return
        if answer.launched is False:
            # The child's evidence file may still be in flight. Once the
            # committed launch crossed into Popen, only a recorded failure
            # to start can prove this particular launch never happened.
            if answer.handle is not None or fresh.child_outstanding:
                return
            if not _no_launch(conn, fresh):
                conn.rollback()
        elif answer.launched is True and answer.handle is not None:
            # A recovered process identity must come from the original launch.
            # Looking up a bare PID now could name a different process.
            if not ssh_node._persist_detached_handle(
                conn, number, meta, spec, answer.handle
            ):
                conn.rollback()


def watch(store: Store, node: str | None) -> None:
    """Run before normal polling and cancellation while the host watch is held."""
    if not node:
        return
    with store.pool.connection() as conn:
        rows = jobapi.runs(
            conn,
            jobapi.Where(
                executor="ssh_node",
                job_type=watched_jobs("ssh_node"),
                states=["running", "cancel_requested"],
                target_host=node,
                handle_open=False,
            ),
            order="oldest",
        )
    for run in rows:
        if pending(run):
            try:
                _recover_one(store, run.id, node)
            except Exception:
                log.warning(
                    "ssh_node: could not recover submit %d", run.id, exc_info=True
                )
