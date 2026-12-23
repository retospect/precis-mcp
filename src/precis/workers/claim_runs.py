"""Claim job.run work using explicit caller policy in one borrowed transaction.

Read windows without locks, then lock each pick so peers can rank the same window.
Take stamps state, lease, holder and start time together; no later stamp is needed.
Dead claims follow core.lease_dead inside reclaimable and take.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from precis.jobrun import Holder, Run
from precis.workers import claim_holds
from precis.workers.claim_order import Policy
from precis_worker import claims, windows
from precis_worker.claims import Admission, Claimed

__all__ = ["Admission", "Claimed", "Limits", "claim_runs"]

log = logging.getLogger(__name__)


class Limits(windows.Limits):
    """Apply the application's restart policy to the shared capacity limits."""

    @staticmethod
    def restart(run: Run) -> bool:
        """A new launch must earn its place again after lease loss."""
        if run.executor in {"claude_docker", "devin_api"}:
            return claim_holds.detached_handle(run) is None
        return (
            run.executor in {"job_inproc", "ssh_node"}
            and isinstance(run.data, Mapping)
            and isinstance(run.data.get("footprint_req"), Mapping)
            and not run.launch_outstanding
        )


def _report(executor: str, origin: str, count: int, full: bool, paused: int) -> None:
    log.info(
        "claim window executor=%s class=%s rows=%d full=%s paused=%d",
        executor,
        origin,
        count,
        full,
        paused,
    )


def claim_runs(
    connection: Any,
    *,
    executor: str,
    host: str,
    target: str | None,
    holder: Holder,
    lease: timedelta,
    code: str | None,
    limit: int,
    now: datetime,
    policy: Policy,
    usage: Mapping[str, float],
    ticks: int,
    limits: Limits,
    types: Collection[str],
    window: int = 250,
    reclaim: bool = True,
    reclaim_counts: bool = False,
    paused: Callable[[Sequence[Run]], Collection[int]],
    recheck: Callable[[Sequence[Run]], Collection[int]] | None = None,
    admit: Callable[[Run, bool], Admission | None],
    refund: Callable[[Run, Any], None],
    serialize: Callable[[str], bool],
    ready: Callable[[Run], bool] | None = None,
    unavailable: Sequence[int] = (),
    reconsider: Callable[[], Collection[int]] | None = None,
    restarts: Sequence[int] = (),
    unreadable: Sequence[int] = (),
    paused_dead: Sequence[int] = (),
) -> Claimed:
    """Reclaim dead leases, then rank and take waiting runs without committing.

    Callbacks borrow the same transaction. A reservation left by an earlier
    claim without a recorded effect is refunded before admission, even when
    admission refuses the run; with reclaim off a waiting run keeps its own.
    If ready declines to lock an earlier slot, leave the original claim intact.
    Returned runs are exactly the snapshots from take, before any data patch.
    """
    if limit <= 0:
        raise ValueError("Pass a positive claim limit")
    if not types:
        return Claimed([], ticks, ())
    scope = windows.Scope(
        executor=executor,
        host=host,
        target=target,
        types=tuple(sorted(set(types))),
        unavailable=unavailable,
        restarts=restarts,
        unreadable=unreadable,
        paused_dead=paused_dead,
    )
    request = claims.Request(
        scope=scope,
        holder=holder,
        lease=lease,
        code=code,
        limit=limit,
        now=now,
        policy=policy.resolved(),
        usage=usage,
        ticks=ticks,
        limits=limits,
        window=window,
        reclaim=reclaim,
        reclaim_counts=reclaim_counts,
    )
    hooks = claims.Hooks(
        paused=paused,
        recheck=paused if recheck is None else recheck,
        admit=admit,
        refund=refund,
        serialize=serialize,
        ready=ready,
        reconsider=reconsider,
        restart=limits.restart,
        detached=claim_holds.detached_handle,
        report=_report,
    )
    return claims.claim_runs(connection, request, hooks)
