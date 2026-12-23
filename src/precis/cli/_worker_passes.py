"""Build the installed worker's selected passes in execution order."""

from __future__ import annotations

import os
from collections.abc import Set
from contextlib import ExitStack
from threading import Event

from precis.store import Store
from precis.workers.runner import BatchResult, RefPass

PASSES = (
    "job_coordinator",
    "job_ssh_node",
    "job_inproc",
    "derive",
    "maintenance",
    "quota_probe",
    "quota_check",
    "wake_runner",
    "sweeper",
    "heartbeat",
)


def build_ref_passes(
    store: Store,
    selected: Set[str],
    *,
    once: bool,
    stack: ExitStack,
    dsn: str,
    stop: Event,
) -> list[RefPass]:
    """Only import the executors selected for this worker process."""
    ref_passes: list[RefPass] = []

    if "job_coordinator" in selected:
        from precis.workers.executors.coordinator import (
            run_coordinator_pass,
        )

        def _job_coordinator_pass(batch_size: int) -> BatchResult:
            r = run_coordinator_pass(store, limit=min(batch_size, 4))
            return BatchResult.from_dict("job_coordinator", r)

        ref_passes.append(_job_coordinator_pass)

    if "job_ssh_node" in selected:
        from precis.workers.executors.ssh_node import run_ssh_node_pass

        def _job_ssh_node_pass(batch_size: int) -> BatchResult:
            r = run_ssh_node_pass(store, limit=min(batch_size, 2))
            return BatchResult.from_dict("job_ssh_node", r)

        ref_passes.append(_job_ssh_node_pass)

    if "job_inproc" in selected:
        from precis.workers.executors.job_inproc import run_job_inproc_pass

        def _job_inproc_pass(batch_size: int) -> BatchResult:
            r = run_job_inproc_pass(store, limit=1)
            return BatchResult.from_dict("job_inproc", r)

        ref_passes.append(_job_inproc_pass)

    if "derive" in selected:
        from mcp_dispatch_pg import Pool

        from precis.content import is_copied
        from precis.derive.loop import configured_embedder, drain_once
        from precis.utils.db import with_tcp_keepalive

        if not is_copied(store):
            raise SystemExit(
                "derive: database has not been copied. Run precis port first"
            )
        embedder = configured_embedder()
        pool = stack.enter_context(
            Pool(with_tcp_keepalive(dsn), process=f"worker-derive-{os.getpid()}")
        )

        def _derive_pass(batch_size: int) -> BatchResult:
            counts = drain_once(pool, batch=batch_size, embed=embedder, stop=stop)
            return BatchResult(
                handler="derive",
                claimed=sum(row["claimed"] for row in counts.values()),
                ok=sum(row["ok"] + row["skipped"] for row in counts.values()),
                failed=sum(
                    row["retry"] + row["parked"] + row["lost"]
                    for row in counts.values()
                ),
                extra={"artifacts": counts},
            )

        ref_passes.append(_derive_pass)

    if "maintenance" in selected:
        from precis.workers.maintenance import scheduled

        ref_passes.append(scheduled(store))

    if "quota_probe" in selected:
        from precis.workers.quota_probe import run_quota_probe_pass

        def _quota_probe_pass(batch_size: int) -> BatchResult:
            del batch_size
            return run_quota_probe_pass(store, once=once)

        ref_passes.append(_quota_probe_pass)

    if "quota_check" in selected:
        from precis.workers.quota_check import run_quota_check_pass

        def _quota_check_pass(batch_size: int) -> BatchResult:
            del batch_size
            return run_quota_check_pass(store, once=once)

        ref_passes.append(_quota_check_pass)

    if "wake_runner" in selected and once:
        from precis.workers.wake_runner import wake_pass_for_runner

        def _wake_runner_pass(batch_size: int) -> BatchResult:
            return wake_pass_for_runner(store, batch_size)

        ref_passes.append(_wake_runner_pass)

    if "sweeper" in selected:
        from precis.workers.sweeper import run_sweeper_pass

        def _sweeper_pass(batch_size: int) -> BatchResult:
            return run_sweeper_pass(store, limit=batch_size)

        ref_passes.append(_sweeper_pass)

    if "heartbeat" in selected:
        from precis.workers.heartbeat import run_heartbeat_pass

        def _heartbeat_pass(batch_size: int) -> BatchResult:
            return run_heartbeat_pass(store)

        ref_passes.append(_heartbeat_pass)
    return ref_passes
