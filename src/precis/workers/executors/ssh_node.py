"""ssh_node executor — claim a job and run it on a remote node.

Sibling of :mod:`claude_inproc` / :mod:`coordinator`: a
``run_ssh_node_pass`` function the CLI registers as a ``RefPass``.
Where ``claude_inproc`` spawns ``claude -p`` locally, ``ssh_node`` hands
the job to its plugin, which typically shells out to
``ssh <node> docker run …`` (precis-dft's ``gpaw_relax``, catpath's
``autocatpath_seed`` are the known consumers).

This executor runs **plugin dispatchers only** — it has no in-tree
built-in switch (``claude_inproc`` keeps ``fix_gripe`` / ``plan_tick``).

**Detached submit/poll (gr187627) — the preferred protocol.** A job_type that sets
BOTH ``spec.submit`` and ``spec.poll`` never blocks a worker pass: each
pass polls every in-flight handle THIS host submitted (cheap — a status
check, a lease renewal), then claims + ``submit()``s any newly-queued
work (also non-blocking — the plugin owns HOW it detaches: ``nohup``,
``docker run -d``, ``sbatch``). The worker's pass rotation stays live for
the whole multi-hour run — heartbeats keep beating, other passes (nursery,
sweeper, dispatch) keep running on the same rotation. See
:class:`precis.workers.job_types.JobTypeSpec`'s docstring for the exact
``submit``/``poll`` contract.

**Legacy blocking ``dispatch`` — deprecated, kept for backward compat.**
A job_type with only ``spec.dispatch`` still works exactly as before: the
call blocks the claiming worker's whole pass for the run's duration
(the original gr187627 bug — 7 of 8 running seeds were deploy-bounce
orphans during one live incident because the blocking dispatch starved
heartbeats long enough to trip host-dark). ``ssh_node`` logs a
deprecation warning (once per process per job_type) naming gr187627 the
first time it falls back to this mode, so an unmigrated plugin's
operational cost stays visible without being fatal.

Each pass:

0. **Poll** in-flight (``STATUS:running`` + ``meta.compute_handle``)
   detached jobs pinned to this host: ``spec.poll(ctx, handle)`` — renews
   the lease while still running, lets the plugin drive it terminal via
   ``ctx`` when done. A row carrying ``meta.kill_requested`` (§B-2,
   ``precis jobs kill`` — an operator-requested force-kill, e.g. the
   injected-hang drill) is terminalized the SAME way, at THIS poll tick,
   ahead of the deadline check below — takes effect at the next poll for a
   detached job; a no-op for a legacy blocking ``dispatch`` (below) until
   that call returns, since this executor can't observe it mid-run. Past
   ``meta.deadline`` (stamped at submit time, §H
   piece 2), the pass terminalizes the job itself. A legacy process
   handle first needs a same-pass live poll on its owning node to authorize
   that deadline kill. A never-completing ``poll`` would otherwise renew the
   lease forever, and the sweeper's own wall-clock retirement (§H piece 6)
   leaves no other termination path for a detached job_type.
   A ``STATUS:cancel_requested`` row has left this poll set (and is not
   claimable), so :func:`_cancelling_jobs` + :func:`_cancel_one` drive it
   to ``STATUS:cancelled`` instead — TERM the group, KILL after a grace —
   or the detached compute would run unwatched (gr567620). A handle whose
   process identity cannot be verified is never signalled; while the
   plugin can still observe the child (``spec.poll``) the row then holds
   ``cancel_requested`` and follows its real outcome for as long as the
   child runs — ``meta.deadline`` bounds the compute, not the record, and
   a blind cancel dropped a land's post-steps while its ship ran on
   (gr572654).
0.5. **Reap** detached orphans (gr520866): a terminal job still carrying
   ``meta.compute_handle`` — terminalized by a path that skipped
   ``spec.kill`` (the crash-loop guard, a sweeper transition, a direct
   STATUS tag) — leaves its detached child running unbounded.
   :func:`_reap_detached_orphans` claims unreleased handles after a 120s
   grace and calls the plugin's ``kill`` only when boot ID and process
   start ticks match on this host. Unverifiable identities are skipped.
1. Claim up to ``limit`` ``kind='job'`` rows with
   ``meta.executor == 'ssh_node'``, ``STATUS:queued``, lease expired
   or absent, not terminal — ``FOR UPDATE … SKIP LOCKED``.
2. Lease + ``STATUS:running`` under the claim tx. The lease must
   outlive the compute (GPAW relaxes run for hours), so it's sized from
   ``resources.wall_seconds`` or a declared job-type cap, plus margin.
3. Per claimed job: resolve the job_type, cancel-poll, then either
   ``spec.submit(ctx, spec)`` (detached — returns immediately, the
   handle is persisted to ``meta.compute_handle`` for the next pass's
   poll step) or the legacy blocking ``spec.dispatch(ctx, spec)``.

Concurrency: a legacy blocking dispatch occupies the worker thread for
the whole run, so the default ``limit`` stays 1 — a detached submit/poll
job_type could safely raise it, but the default is conservative until
every known consumer has migrated.
"""

from __future__ import annotations

import logging
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg

from precis import jobapi, jobrun
from precis.store.advisory import try_xact_advisory_lock
from precis.utils import job_footprint
from precis.workers import admission, claim_budget, claim_holds, run_state
from precis.workers.executors._common import (
    CANCEL_REQUESTED as _CANCEL_REQUESTED,
)
from precis.workers.executors._common import (
    CANCELLED as _CANCELLED,
)
from precis.workers.executors._common import (
    FAILED as _FAILED,
)
from precis.workers.executors._common import (
    JOB_EVENT_KIND as _JOB_EVENT_KIND,
)
from precis.workers.executors._common import (
    MAX_ATTEMPTS,
    claim_executor_jobs,
)
from precis.workers.executors._common import (
    ORPHAN_REAP_GRACE_S as _ORPHAN_REAP_GRACE_S,
)
from precis.workers.executors._common import (
    RECLAIM_WHY_READOPT as _RECLAIM_WHY_READOPT,
)
from precis.workers.executors._common import (
    RUNNING as _RUNNING,
)
from precis.workers.executors._common import (
    TERMINAL as _TERMINAL,
)
from precis.workers.executors._common import (
    TIMED_OUT as _TIMED_OUT,
)
from precis.workers.executors._common import (
    append_chunk as _append_chunk,
)
from precis.workers.executors._common import (
    is_cancel_requested as _is_cancel_requested,
)
from precis.workers.executors._common import (
    record_failure as _record_failure,
)
from precis.workers.executors._common import (
    set_meta as _set_meta,
)

# Reuse the DispatchContext builder the coordinator already shares
# from claude_inproc (it's executor-agnostic — closures over the
# store handle + ref_id).
from precis.workers.executors._dispatch import _build_dispatch_context
from precis.workers.job_types import (
    JobTypeSpec,
    Reconcile,
    get_job_type,
    known_job_types,
)
from precis.workers.services import watched_jobs

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.workers.executors._context import DispatchContext

log = logging.getLogger(__name__)

_EXECUTOR_NAME = "ssh_node"

#: Advisory-lock namespace (int4, "ssnw") of a host's watch steps
#: (:func:`_watch_lock`); the second key is ``hashtext`` of the node name.
_WATCH_LOCK_NS = 0x73736E77
#: How long one worker may hold the watch lock. The steps take seconds; a
#: poll that hangs must not stop the host's other worker from watching, so
#: past this the server drops the lock connection and the lock with it.
_WATCH_LOCK_MAX = "900s"

#: Lease floor + margin (seconds). The lease is
#: ``max(_LEASE_FLOOR_S, max(resources.wall_seconds, type cap) +
#: _LEASE_MARGIN_S)`` when either budget exists, so a slow relax
#: cannot expire its own lease and get double-claimed mid-run.
_LEASE_FLOOR_S = 7200
_LEASE_MARGIN_S = 3600

#: Max run-attempts before a job is treated as poison — re-exported from
#: ``_common`` (§H piece 3: the bump + the cap are now generalized/shared
#: across every ``reclaim_stale_running`` executor; this module just keeps
#: the historical name so existing call sites / tests are unaffected).
#: Crash recovery (``reclaim_stale_running``) re-runs a job whose worker
#: died mid-dispatch, but a job that crashes the worker *every* time would
#: steal itself forever — epoch and expiry reclaims both exhaust the
#: budget; the reason remains visible in meta.reclaims.
_MAX_ATTEMPTS = MAX_ATTEMPTS


def _lease_seconds(meta: dict[str, Any], spec: JobTypeSpec | None = None) -> int:
    """Size the first lease from the same wall bound as blocking dispatch."""
    return max(_LEASE_FLOOR_S, _wall_bound_seconds(meta, spec))


def _deadline_epoch(meta: dict[str, Any], spec: JobTypeSpec | None = None) -> float:
    """Wall-clock kill deadline (unix epoch seconds) for a detached
    submit (§H piece 2) — stamped once at submit time so ``_poll_one``
    has a termination bound even though a never-completing ``poll`` would
    otherwise renew the lease forever (no other wall-clock backstop exists
    once the sweeper retires for lease-owning executors, §H piece 6).

    Mirrors ``claude_docker``'s ``deadline = time.time() + wall_seconds``
    shape: the job's declared ``resources.wall_seconds`` plus the same
    margin :func:`_lease_seconds` uses, when declared; falls back to the
    lease horizon itself (:func:`_lease_seconds`, which is already
    ``max(floor, wall + margin)``) when the job declares no wall_seconds
    at all — so an undeclared-budget job still gets SOME bound rather than
    an unbounded poll.
    """
    return time.time() + _wall_bound_seconds(meta, spec)


def _wall_bound_seconds(meta: dict[str, Any], spec: JobTypeSpec | None = None) -> int:
    """Wall-clock bound (seconds) for one job: declared
    ``resources.wall_seconds`` or the job type's own cap, whichever is
    longer, plus :data:`_LEASE_MARGIN_S`; the lease floor when neither is
    declared. Shared by the initial lease, detached deadline and legacy
    blocking-dispatch cutoff, so a type's compute cannot outlive the lease
    before it reaches its own configured timeout."""
    resources = (meta.get("params") or {}).get("resources") or {}
    wall = int(resources.get("wall_seconds", 0) or 0)
    from precis.jobapi import effective_wall_seconds

    wall = int(effective_wall_seconds(meta) or 0)
    type_cap = (
        math.ceil(spec.wall_seconds())
        if spec is not None and spec.wall_seconds is not None
        else 0
    )
    if wall or type_cap:
        return max(wall, type_cap) + _LEASE_MARGIN_S
    return _LEASE_FLOOR_S


#: Job_type names already warned-about this process (§H piece 4): the
#: legacy-blocking-dispatch deprecation fires once per job_type, not once
#: per job — an unmigrated plugin still blocking every pass is a per-type
#: operational fact, not per-job noise.
_warned_legacy_job_types: set[str] = set()

#: How many orphaned detached computes one pass visits — bounded so a deep
#: terminal backlog can't make a tick expensive; drains oldest-first.
_ORPHAN_REAP_LIMIT = 25

# ``_ORPHAN_REAP_GRACE_S`` (``_common.ORPHAN_REAP_GRACE_S``) lets a terminal
# poll finish exiting before its handle counts as orphaned.


#: TERM→KILL grace for a ``STATUS:cancel_requested`` detached job
#: (gr567620), spread across poll ticks via ``meta.cancel_term_at`` /
#: ``meta.cancel_kill_at`` — the pass never blocks on the wait. Same 30 s
#: the in-proc child supervisor gives a group to exit
#: (``child_compute.DEFAULT_GRACE_S``).
_CANCEL_KILL_GRACE_S = 30.0

#: Identity failures that prove the recorded child is GONE — the host
#: rebooted (``boot-id-mismatch``) or the group leader's process slot was
#: recycled (``start-time-mismatch``). The poll still gets its word first
#: in :func:`_cancel_unverifiable` — a ship that finished before dying
#: left its real outcome in the exit file — but a live process at the
#: slot is foreign, so a poll that cannot settle the record is watching
#: nothing, forever. The other reasons (``missing-identity``,
#: ``identity-unreadable``, ``invalid-handle``) leave the child plausibly
#: alive: the row keeps following.
_CANCEL_DEAD_CHILD_REASONS = frozenset({"boot-id-mismatch", "start-time-mismatch"})


def _detached_pgid(handle: Any) -> int | None:
    """Validate the exact group the kill hook uses; never fall back to pid."""
    if not isinstance(handle, dict):
        return None
    value = handle.get("pgid")
    if value is None:
        return None
    try:
        pgid = int(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if pgid <= 1 or pgid == os.getpgrp():
        return None
    return pgid


def _detached_group_alive(handle: Any) -> bool:
    """Probe group liveness; this alone never establishes process identity."""
    pgid = _detached_pgid(handle)
    if pgid is None:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:
        # Not ours: permission to observe a group is not permission to kill it.
        return False
    except OSError:
        return False


def _handle_log_mtime(handle: Any) -> datetime | None:
    """mtime of a detached job's session log on THIS host, or ``None``.

    ``_polling_jobs`` only hands this host jobs pinned to it (a NULL pin
    on a node-less worker), so a stat here is the session's true
    freshness — persisted to ``meta.log_fresh_at`` by every non-terminal
    poll so the unpinned ``factory_rescue_tick`` reads it cluster-wide
    (td639132: a tick claimed by another host stats a path it cannot
    see). ``None`` on a non-dict handle, no ``log`` key, or an
    unreadable path."""
    if not isinstance(handle, dict):
        return None
    raw = handle.get("log")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromtimestamp(Path(raw).stat().st_mtime, UTC)
    except OSError:
        return None


def _detached_identity_reason(handle: Any) -> str | None:
    """Fail closed unless the local group leader has the recorded identity."""
    pgid = _detached_pgid(handle)
    if pgid is None:
        return "invalid-handle"
    if sys.platform == "darwin":
        return _darwin_identity_reason(handle, pgid)
    if not handle.get("boot_id") or handle.get("start_time") is None:
        return "missing-identity"
    try:
        start_time = int(handle["start_time"])
        if start_time < 0:
            return "invalid-handle"
        if (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            != handle["boot_id"]
        ):
            return "boot-id-mismatch"
        # comm (field 2) can include spaces and ')'. Field 22 is offset
        # 19 after its final ')', not offset 21 of whitespace-split stat.
        try:
            stat = Path(f"/proc/{pgid}/stat").read_text(
                encoding="utf-8", errors="replace"
            )
        except FileNotFoundError:
            # Boot matched, but a missing leader does not prove its group
            # is gone: descendants can outlive it. Only ESRCH permits
            # scratch cleanup; this path never authorizes a kill.
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return "group-unavailable"
            except OSError:
                pass
            return "identity-unreadable"
        if int(stat.rsplit(")", 1)[1].split()[19]) != start_time:
            return "start-time-mismatch"
    except (OSError, ValueError, TypeError, IndexError, UnicodeError):
        return "identity-unreadable"
    return None


def _darwin_ps_identity(pgid: int) -> str | None:
    """Start time + user from ``ps`` — the Darwin process identity
    (``/proc`` does not exist there); ``None`` when ``ps`` cannot answer —
    a dead leader or a broken ``ps``, never proof the group is gone.
    Mirrors ``run_slice._darwin_process_identity``, the launch-side mint."""
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=,user=", "-p", str(pgid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    identity = " ".join(result.stdout.split())
    return identity if result.returncode == 0 and identity else None


def _darwin_identity_reason(handle: dict[str, Any], pgid: int) -> str | None:
    """The Darwin half of :func:`_detached_identity_reason`: the recorded
    ``ps_identity`` must still match ``ps``'s read of the group leader —
    the same fail-closed shape as the Linux ``/proc`` branch."""
    expected = handle.get("ps_identity")
    if not expected:
        return "missing-identity"
    current = _darwin_ps_identity(pgid)
    if current == expected:
        return None
    if current is not None:
        # A live leader with a DIFFERENT identity: the recorded child is
        # gone and its slot was recycled — never signal it.
        return "start-time-mismatch"
    # ps read nothing — a dead leader does not prove its group is gone
    # (descendants can outlive it). Only ESRCH permits the
    # group-unavailable read; this branch never authorizes a kill.
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return "group-unavailable"
    except OSError:
        pass
    return "identity-unreadable"


def _proc_identity(pgid: int) -> tuple[str, int] | None:
    """``(kernel boot_id, process start ticks)`` of ``pgid`` from ``/proc``
    — the pair :func:`_detached_identity_reason` re-reads; ``None`` when
    ``/proc`` lacks them (not Linux, or the leader already exited). The
    same read the plugins' submits do at launch."""
    try:
        boot_id = (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        )
        # comm (field 2) can include spaces and ')'. Field 22 is offset
        # 19 after its final ')', not offset 21 of whitespace-split stat.
        stat = Path(f"/proc/{pgid}/stat").read_text(encoding="utf-8")
        start_time = int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError, UnicodeError):
        return None
    return boot_id, start_time


def _stamp_handle_identity(handle: dict[str, Any]) -> None:
    """Fill the process-identity keys a submit left out (gr572654).

    Every detached identity gate — the cancel drive, the wall-clock kill,
    the orphan reaper — fails closed on a handle that cannot name its
    process, and a cancel that cannot signal the child used to drop the
    record while the compute ran on. ``boot_id`` + ``start_time`` are the
    Linux pair; ``ps_identity`` (start time + user) is the Darwin one. A
    plugin's own stamp, read closer to the spawn, always wins."""
    pgid = _detached_pgid(handle)
    if pgid is None:
        return
    if sys.platform == "darwin":
        if not handle.get("ps_identity"):
            identity = _darwin_ps_identity(pgid)
            if identity:
                handle["ps_identity"] = identity
        return
    if handle.get("boot_id") and handle.get("start_time") is not None:
        return
    identity = _proc_identity(pgid)
    if identity is not None:
        handle["boot_id"], handle["start_time"] = identity


def _run_meta(run: jobapi.Run) -> dict[str, Any]:
    """Project retained compute columns for the detached protocol."""
    fields = claim_holds.metadata(run)
    if not isinstance(fields.get("footprint_req"), Mapping):
        # Older unstructured handlers expect the worker to supply this pin.
        fields["params"] = {**(run.params or {}), "target_node": run.target_host}
    fields.update(
        {
            "compute_handle": run.handle,
            "compute_handle_released": not run.handle_open,
            "deadline": run.deadline.timestamp() if run.deadline is not None else None,
        }
    )
    return fields


def _readoptable(meta: dict[str, Any], node: str | None) -> bool:
    """True when a reclaimed row's detached compute is provably still the
    process this node launched and still inside its wall-clock deadline.

    Identity is boot ID + process start time of the group leader
    (:func:`_detached_identity_reason`), not pid alone — pids recycle
    across a day of restarts — plus a live group.  A row with no
    ``meta.deadline`` is never re-adoptable: without the bound a hung
    child could be re-adopted forever (gr541147). A parked handle —
    ``not_before`` set by a plugin that defers, e.g. land_slice — has no
    process; it is re-adoptable on its deadline alone."""
    handle = meta.get("compute_handle")
    if not isinstance(handle, dict) or meta.get("compute_handle_released"):
        return False
    if claim_holds.target_node(meta) != node:
        return False
    deadline = meta.get("deadline")
    try:
        if deadline is None or time.time() > float(deadline):
            return False
    except (TypeError, ValueError):
        return False
    if handle.get("not_before"):
        return True
    if handle.get("recovered_exit"):
        return False
    return _detached_identity_reason(handle) is None and _detached_group_alive(handle)


def _refund_readopt_attempt(
    store: Store, conn: Any, ref_id: int, meta: dict[str, Any]
) -> None:
    """Undo the attempt ``claim_executor_jobs`` just counted for this
    reclaim and relabel it a re-adoption: a worker restart that finds the
    job's compute alive is not the job crashing.  Before gr541147 three
    deploys failed any seed longer than three restart gaps, and the
    poison path then killed its healthy child."""
    reclaims = list(meta.get("reclaims") or [])
    if not reclaims or reclaims[-1].get("why") == _RECLAIM_WHY_READOPT:
        return
    reclaims[-1] = {**reclaims[-1], "why": _RECLAIM_WHY_READOPT}
    attempts = max(0, int(meta.get("attempts") or 0) - 1)
    meta["attempts"] = attempts
    meta["reclaims"] = reclaims
    _set_meta(conn, ref_id, attempts=attempts, reclaims=reclaims)
    parked = meta["compute_handle"].get("not_before")
    found = (
        f"parked detached job (retry after {parked})"
        if parked
        else f"detached compute pid={meta['compute_handle'].get('pid')} alive"
    )
    _append_chunk(
        store,
        ref_id,
        _JOB_EVENT_KIND,
        f"runner: worker restart found {found} — re-adoption, not "
        "counted as a run attempt",
        conn=conn,
    )


def _orphaned_detached_jobs(
    store: Store, node: str | None, *, limit: int
) -> list[tuple[int, str, dict[str, Any]]]:
    """Unreleased identity-bearing handles, terminal on this node for 120s."""
    with store.pool.connection() as conn:
        runs = jobapi.runs(
            conn,
            jobapi.Where(
                executor=_EXECUTOR_NAME,
                job_type=watched_jobs(_EXECUTOR_NAME),
                states=list(_TERMINAL),
                target_host=node,
                handle_open=True,
                time="finished_at",
                until=datetime.now(UTC) - timedelta(seconds=_ORPHAN_REAP_GRACE_S),
            ),
            order="oldest",
        )
        return [
            (run.id, (run.data or {}).get("title") or run.job_type, _run_meta(run))
            for run in sorted(runs, key=lambda run: run.id)
            if node is not None
            and run.target_host == node
            and isinstance(run.handle, dict)
            and "boot_id" in run.handle
            and "detached_orphan_reaped" not in (run.data or {})
            and "detached_orphan_skipped" not in (run.data or {})
        ][:limit]


def _reap_detached_job(
    store: Store,
    conn: Any,
    ref_id: int,
    title: str,
    meta: dict[str, Any],
    *,
    node: str | None,
    require_grace: bool = True,
) -> bool:
    """Claim and identity-check one orphan, holding the row lock through cleanup.

    The conditional UPDATE arbitrates competing passes. The provisional
    stamp is replaced by the final outcome in the same transaction; a
    competing UPDATE rechecks its predicates after the winner commits.
    Poison-guard uses its existing claim transaction and bypasses grace.
    """

    handle = meta.get("compute_handle")
    if isinstance(handle, dict) and handle.get("not_before"):
        return False  # parked: no process, nothing to kill or skip-log
    stamp = {"at": datetime.now(UTC).isoformat(), "action": "claimed"}
    claimed: tuple[Any, ...] | None
    run = jobapi.hold(conn, ref_id)
    if (
        run is None
        or run.executor != _EXECUTOR_NAME
        or run.state not in _TERMINAL
        or not run.handle_open
        or run.handle != handle
        or node is None
        or run.target_host != node
        or "detached_orphan_reaped" in (run.data or {})
        or "detached_orphan_skipped" in (run.data or {})
        or (
            require_grace
            and (
                run.finished_at is None
                or run.finished_at
                >= datetime.now(UTC) - timedelta(seconds=_ORPHAN_REAP_GRACE_S)
            )
        )
    ):
        return False
    _set_meta(conn, ref_id, detached_orphan_reaped=stamp)
    claimed = (run.id, run.finished_at is not None)
    if claimed is None:
        return False

    reason = _detached_identity_reason(handle)
    spec = get_job_type(str(meta.get("job_type") or ""))
    if reason is None and not _detached_group_alive(handle):
        reason = "group-unavailable"
    if reason is None and (spec is None or spec.kill is None):
        reason = "no-kill-hook"
    ctx = replace(
        _build_dispatch_context(store, ref_id, title, meta),
        completion_stamped=bool(claimed[1]),
    )
    if reason is None:
        assert spec is not None and spec.kill is not None
        try:
            spec.kill(ctx, handle)
        except Exception:  # pragma: no cover — defensive
            reason = "kill-raised"
            log.warning("ssh_node: orphan kill of job %d raised", ref_id, exc_info=True)
    if (
        reason in (None, "group-unavailable")
        and ctx.completion_stamped
        and spec is not None
        and spec.reap is not None
    ):
        # A missing group needs no signal, but its terminal job still owns
        # scratch. Identity failures must retain the directory untouched.
        try:
            spec.reap(ctx, handle)
        except Exception:  # pragma: no cover — defensive
            log.warning("ssh_node: orphan reap of job %d raised", ref_id, exc_info=True)
    if reason is not None:
        _set_meta(
            conn,
            ref_id,
            detached_orphan_reaped=None,
            detached_orphan_skipped={
                "at": datetime.now(UTC).isoformat(),
                "reason": reason,
            },
        )
        jobrun.handle_close(conn, ref_id)
        summary = f"runner: skipped orphaned detached compute — {reason}"
    else:
        marks: dict[str, Any] = {}
        jobrun.handle_close(conn, ref_id)
        marks["open_tag"] = "reaped:detached-orphan"
        _set_meta(
            conn,
            ref_id,
            detached_orphan_reaped={
                "at": datetime.now(UTC).isoformat(),
                "action": "killed",
            },
            **marks,
        )
        summary = "runner: reaped orphaned detached compute of terminal job — killed"
    _append_chunk(store, ref_id, _JOB_EVENT_KIND, summary, conn=conn)
    return True


def _reap_detached_orphans(
    store: Store, node: str | None, *, limit: int = _ORPHAN_REAP_LIMIT
) -> int:
    """Backstop external terminalizations; legacy/released handles are excluded.

    No kill without matching boot ID and process start ticks. A missing
    leader permits only scratch cleanup after matching boot and confirming
    the entire group is gone. Claim and final stamp share a transaction.
    """
    reaped = 0
    for ref_id, title, meta in _orphaned_detached_jobs(store, node, limit=limit):
        with store.pool.connection() as conn:
            reaped += _reap_detached_job(store, conn, ref_id, title, meta, node=node)
            conn.commit()
    return reaped


@contextmanager
def _watch_lock(store: Store, node: str | None) -> Iterator[bool]:
    """Whether THIS worker runs the pass's watch steps (poll, cancel,
    orphan reap) on this tick.

    Those steps act on every in-flight job pinned to the host and claim
    nothing, and two workers on one host both run this pass — the
    gateway's catch-all and its slices lane (gr548810). Unguarded, each
    polled every job, so a job type's done step ran once per worker: at
    the same time when it was slow (one ``ci_red_digest`` minted its
    sibling fix node twice and posted every brief twice), or back to back
    off a job list read before the other worker finished (gr741091).

    One transaction-scoped advisory lock per host serialises them
    (:func:`precis.store.advisory.try_xact_advisory_lock`: its own
    connection, pgbouncer-safe, gone with a dead holder). The loser skips
    the tick — the holder is doing the same work — and
    :func:`_watch_in_flight` reads its job lists inside the lock, so a
    later holder sees what an earlier one finished.

    A lock connection that cannot be opened yields ``True``: the steps
    then run unguarded, as they always did, because a host that stops
    watching its jobs is the worse failure. For the same reason the lock
    is lost after :data:`_WATCH_LOCK_MAX`: a holder stuck in one poll
    does not keep the host's other worker out for good. A store built
    on a ready pool has no DSN to open the lock connection with and runs
    unguarded too."""
    if not store.dsn:
        yield True
        return
    try:
        cm = try_xact_advisory_lock(
            store.dsn,
            _WATCH_LOCK_NS,
            text_key=node or "",
            idle_timeout=_WATCH_LOCK_MAX,
            application_name="precis ssh_node watch",
        )
        held = cm.__enter__()
    except psycopg.OperationalError as exc:
        log.warning("ssh_node: watch lock unavailable (%s) — running unguarded", exc)
        yield True
        return
    try:
        yield held
    finally:
        cm.__exit__(None, None, None)


def _watch_context(
    store: Store, ref_id: int, title: str, meta: dict[str, Any]
) -> DispatchContext:
    """Consume the internal watch flag before passing job data to a callback."""
    ctx = _build_dispatch_context(store, ref_id, title, meta)
    ctx = replace(ctx, watch_only=bool(meta.pop("_watch_only", False)))
    return ctx


def _watch_in_flight(store: Store, node: str | None) -> tuple[int, int]:
    """Steps 0-0.6 of the pass, under :func:`_watch_lock`: poll the
    in-flight detached jobs pinned to this host, drive the cancelling ones
    to cancelled, reap orphaned computes, then run the job types' host
    updates. Returns ``(ok, failed)``."""
    from precis.workers.executors import ssh_recovery

    run_state.settle_abandoned_cancels(store, _EXECUTOR_NAME)
    ssh_recovery.watch(store, node)
    ok = 0
    failed = 0

    # 0) Poll in-flight detached jobs pinned to this host (§H piece 4) —
    # cheap, never blocks longer than one status check per handle.
    for ref_id, title, meta in _polling_jobs(store, node):
        try:
            # Built once here — the (store, ref_id, title, meta) cluster
            # this job needs, threaded onward through _poll_one /
            # _kill_and_terminalize as one DispatchContext.
            ctx = _watch_context(store, ref_id, title, meta)
            terminal = _poll_one(ctx)
        except Exception as exc:  # pragma: no cover — defensive
            failed += 1
            log.warning(
                "ssh_node: poll of job %d raised: %s", ref_id, exc, exc_info=True
            )
            continue
        if terminal:
            ok += 1
        # False (still running) is a no-op: _poll_one renewed the lease
        # or deferred a contended legacy deadline until the next pass.

    # 0b) Drive STATUS:cancel_requested detached jobs to cancelled
    # (gr567620): the status left the running poll set and is not
    # claimable, so without this loop the remote compute runs unwatched.
    for ref_id, title, meta in _cancelling_jobs(store, node):
        try:
            ctx = _watch_context(store, ref_id, title, meta)
            terminal = _cancel_one(ctx)
            _settle_job_holds(ctx, terminal)
        except Exception as exc:  # pragma: no cover — defensive
            failed += 1
            log.warning(
                "ssh_node: cancel of job %d raised: %s",
                ref_id,
                exc,
                exc_info=True,
            )
            continue
        if terminal:
            ok += 1
        # False (TERM sent, inside the KILL grace) is a no-op until the
        # next pass re-checks the group.

    # 0.5) Reap detached computes left orphaned by terminalization paths
    # that skipped spec.kill (gr520866: the poison-guard fail below, the
    # sweeper's dead-node/off-lane transitions, a direct STATUS tag) —
    # before claiming anything new, so freed memory/GPU is back before
    # the next submit.
    _reap_detached_orphans(store, node)

    return ok, failed


def run_ssh_node_pass(store: Store, *, limit: int = 1) -> dict[str, int]:
    """Process up to ``limit`` ssh_node jobs.

    Returns ``{claimed, ok, failed}`` for runner aggregation. ``claimed``
    counts newly (re)claimed rows this tick (submit/dispatch attempts);
    ``ok``/``failed`` cover BOTH the poll step (a handle driven to a clean
    terminal state, or one that raised) and the claim step (a submit/
    dispatch that succeeded/raised, or a poison-fail). Default ``limit=1``
    because a legacy blocking ``dispatch`` still occupies the worker
    thread for the whole run — a submit/poll-only fleet could safely
    raise this.
    """
    node = os.environ.get("PRECIS_NODE")
    ok = 0
    failed = 0

    # 0-0.5) Watch the in-flight jobs pinned to this host — one worker per
    # host at a time (:func:`_watch_lock`); the claim step below is
    # arbitrated by its own row locks and always runs.
    with _watch_lock(store, node) as held:
        if held:
            ok, failed = _watch_in_flight(store, node)

    poisoned: list[tuple[int, str, dict[str, Any]]] = []
    to_run: list[tuple[int, str, dict[str, Any]]] = []
    with store.pool.connection() as conn:
        # Node gate: only the pinned node claims the job, so staging to
        # NFS and running the container happen on the same host (§23 #3).
        # Parent gate: skip jobs
        # whose parent project is paused / halted / asking-user.
        # reclaim_stale_running: steal an expired-lease STATUS:running job whose
        # worker died mid-dispatch (e.g. a deploy restart) — for a legacy
        # blocking dispatch that means dead compute; a detached submit/poll
        # job's compute may still be alive — see ``_run_one``'s note on
        # re-adopting a row that already carries ``meta.compute_handle``.
        rows = claim_executor_jobs(
            conn,
            executor=_EXECUTOR_NAME,
            limit=limit,
            node=node,
            parent_not_paused=True,
            reclaim_stale_running=True,
            respect_reserve=True,
        )
        if not rows:
            conn.commit()
            return {"claimed": 0, "ok": ok, "failed": failed}
        for ref_id, title, meta in rows:
            run = jobapi.get(conn, ref_id)
            if run is None:
                continue
            meta = _run_meta(run)
            # The claim took the run with the executor's floor; size the
            # lease to this job's wall bound, as the old stamp does.
            spec = get_job_type(str(meta.get("job_type") or ""))
            if not claim_holds.renew(
                conn,
                ref_id,
                run_state.proof(claim_holds.captured(meta)),
                timedelta(seconds=_lease_seconds(meta, spec)),
            ):
                continue
            to_run.append((ref_id, title, meta))
        conn.commit()

    for ref_id, title, meta in poisoned:
        _release_job(_build_dispatch_context(store, ref_id, title, meta))
    failed += len(poisoned)
    for ref_id, title, meta in to_run:
        try:
            if meta.get("compute_handle"):
                # Re-adopt (§H, REQUIRED — mirrors claude_docker's
                # re-adopt branch). This claim reclaimed (epoch or expiry
                # arm) a row whose plugin already called ``submit()``
                # under a PRIOR worker generation — the detached compute
                # survives a worker restart independent of the worker, so
                # calling ``submit()`` again here would double-launch it.
                # Never re-submit: STATUS:running + meta.compute_handle is
                # exactly what ``_polling_jobs`` selects, so THIS pass's
                # step-0 poll (or the next pass's, if this reclaim only
                # just re-stamped the stale lease_boot_id that was
                # tripping the epoch arm) resumes ownership by handle —
                # no relaunch. Counts as ok (no new failure surfaced by
                # the reclaim itself).
                _append_chunk(
                    store,
                    ref_id,
                    _JOB_EVENT_KIND,
                    f"runner: re-adopted job {ref_id} (compute_handle "
                    f"{meta.get('compute_handle')!r} already submitted by "
                    "a prior worker generation) — resuming poll, not "
                    "re-submitting",
                )
                ok += 1
                continue
            if meta.get("submit_started_at"):
                # The prior generation died INSIDE the submit window —
                # after committing the intent marker, before persisting
                # the handle. gr191673 failed this loudly; gr708457 lets
                # the job_type's ``reconcile`` hook settle it first: a
                # provable launch is re-adopted, a provable non-launch
                # clears the marker and falls through to a fresh submit,
                # and only true uncertainty keeps the loud failure.
                outcome = _reconcile_mid_submit(store, ref_id, title, meta)
                if outcome == "adopted":
                    ok += 1
                    continue
                if outcome == "failed":
                    failed += 1
                    continue
                with store.pool.connection() as conn:
                    poisoned_resubmit = False
                    conn.commit()
                if poisoned_resubmit:
                    _release_job(_build_dispatch_context(store, ref_id, title, meta))
                    failed += 1
                    continue
                meta.update(
                    submit_started_at=None, submit_attempt=None, submit_host=None
                )
            ctx = _build_dispatch_context(store, ref_id, title, meta)
            if _run_one(ctx):
                # Blocking dispatch cut off at its wall-clock bound: the
                # job was failed by ``_dispatch_bounded``.
                failed += 1
            else:
                ok += 1
        except Exception as exc:  # pragma: no cover — defensive
            failed += 1
            log.warning("ssh_node: job %d raised: %s", ref_id, exc, exc_info=True)
            try:
                with store.pool.connection() as conn:
                    if not claim_holds.current(
                        conn, ref_id, run_state.proof(claim_holds.captured(meta))
                    ):
                        continue
                    _append_chunk(
                        store,
                        ref_id,
                        _JOB_EVENT_KIND,
                        f"runner: uncaught exception: {exc!r}",
                        conn=conn,
                    )
                    # An uncaught exception in the dispatcher is the executor
                    # itself dying, not a physical verdict — INFRA (see
                    # ``_MAX_ATTEMPTS`` guard above for the same reasoning).
                    _set_meta(
                        conn,
                        ref_id,
                        failure_class="infra",
                    )
                    if not run_state.finish(
                        store,
                        ref_id,
                        _FAILED,
                        error=repr(exc),
                        grant=claim_holds.captured(meta),
                        conn=conn,
                    ):
                        conn.rollback()
                        continue
                    conn.commit()
            except Exception:  # pragma: no cover
                log.warning("ssh_node: failed to record failure", exc_info=True)
    return {"claimed": len(rows), "ok": ok, "failed": failed}


def _takeover_watch_only(conn: Any, run: jobapi.Run) -> bool:
    """Recheck only a polling takeover's reserve, claim pause and owner hold.

    An owner hold (job/0011) lets a takeover watch an existing process but never
    start new work, so a held owner keeps the takeover watch-only.
    """
    from precis.jobrun import owner_hold
    from precis.workers import claim_pause
    from precis.workers.executors._common import reserve_host
    from precis.workers.service_config import reserve_active

    holder = run_state._holder()
    if (run.data or {}).get("poll_takeover_holder") != [
        holder.host,
        holder.process,
        holder.boot,
    ]:
        return False
    with claim_pause.run_snapshot(conn, [run]):
        return (
            reserve_active(conn, reserve_host())
            or run.id in claim_pause.paused_records(conn, [run])
            or run.id in claim_pause.paused_parents(conn, [run])
            or run.id in owner_hold.held(conn, [run.id])
        )


@lru_cache(maxsize=256)
def _warn_stranded(number: int, host: str | None, boot: str, generation: int) -> None:
    """Warn once per affected claim while its old worker cannot write the run."""
    log.warning(
        "ssh_node: run %d on %s cannot verify reservation for generation %d "
        "from boot %s. Verify the child has stopped before operator settlement.",
        number,
        host,
        generation,
        boot,
    )


def _reservation_lost(conn: Any, run: jobapi.Run) -> bool:
    if claim_holds.intact(conn, run):
        return False
    if run.launch_outstanding and run.claimed_by is not None:
        _warn_stranded(
            run.id, run.target_host, run.claimed_by.boot, run.claim_generation
        )
    return True


def _watch_grant(conn: Any, run: jobapi.Run) -> jobapi.Run | None:
    """Return a live grant for this locked launch or adopt its existing debit.

    A lapsed lease needs a new generation even on the same boot. A pending
    cancellation must remain cancelled-in-progress through that transfer.
    """
    if run.missing_launch_data or not claim_budget.valid_inputs(run):
        if run.claimed_by is not None:
            _warn_stranded(
                run.id, run.target_host, run.claimed_by.boot, run.claim_generation
            )
        return None
    holder = run_state._holder()
    if run.claimed_by == holder and run.claim_generation:
        if _reservation_lost(conn, run):
            return None
        if jobrun.owns(conn, run.id, run.claim):
            return run
    fresh = claim_holds.takeover(
        conn, run, holder, timedelta(seconds=_lease_seconds(_run_meta(run)))
    )
    if fresh is None:
        _reservation_lost(conn, run)
        return None
    mark = {"poll_takeover_holder": [holder.host, holder.process, holder.boot]}
    jobrun.data_put(conn, fresh.id, mark)
    return replace(fresh, data={**(fresh.data or {}), **mark})


def _polling_jobs(
    store: Store, node: str | None
) -> list[tuple[int, str, dict[str, Any]]]:
    """In-flight detached ssh_node jobs (``STATUS:running`` +
    ``meta.compute_handle``) pinned to this host — mirrors
    ``claude_docker._running_jobs``. A job whose plugin never migrated to
    submit/poll never carries ``compute_handle``, so it's naturally
    invisible here (it's driven the old way, inline in ``_run_one``).
    Native runs owned by a dead holder are taken here before polling,
    independently of the gates for starting new work. Those takeovers retain
    a holder stamp: every subsequent poll is watch-only while the claim's
    operator reserve or record/parent pause predicate blocks it. Capacity is
    irrelevant. Own-holder runs and the old layout keep their polling behavior.
    The stamp is never cleared: it gates the run until completion, and a
    later takeover overwrites it.
    """
    with store.pool.connection() as conn:
        runs = jobapi.runs(
            conn,
            jobapi.Where(
                executor=_EXECUTOR_NAME,
                job_type=watched_jobs(_EXECUTOR_NAME),
                states=[_RUNNING],
                target_host=node,
                handle_open=True,
            ),
            order="oldest",
        )
        from precis.workers.reclaim_guard import readopt

        jobs = []
        for run in sorted(runs, key=lambda run: run.id):
            # Re-read under a nonblocking lock: a concurrent finish or
            # handle close must not turn this takeover into new work.
            fresh = jobapi.try_hold(conn, run.id)
            if (
                fresh is None
                or fresh.state != _RUNNING
                or fresh.target_host != node
                or fresh.handle is None
                or not fresh.handle_open
            ):
                continue
            previous = fresh.claim_generation
            fresh = _watch_grant(conn, fresh)
            if fresh is None:
                continue
            if fresh.claim_generation != previous:
                meta = _run_meta(fresh)
                if _readoptable(meta, node):
                    parked = fresh.handle.get("not_before")
                    found = (
                        f"parked detached job (retry after {parked})"
                        if parked
                        else f"detached compute pid={fresh.handle.get('pid')} alive"
                    )
                    readopt(conn, fresh.id, actor=jobapi.WORKER_ACTOR, found=found)
            meta = _run_meta(fresh)
            meta["_watch_only"] = _takeover_watch_only(conn, fresh)
            jobs.append(
                (
                    fresh.id,
                    (fresh.data or {}).get("title") or fresh.job_type,
                    meta,
                )
            )
        # Plugins use their own connections and holder-checked writes.
        conn.commit()
        return jobs


def _cancelling_jobs(
    store: Store, node: str | None
) -> list[tuple[int, str, dict[str, Any]]]:
    """Detached ssh_node jobs in ``STATUS:cancel_requested`` pinned to this
    host — the cancel sibling of :func:`_polling_jobs` (gr567620).

    ``cancel_requested`` replaced ``running``, so the row left the poll
    set, and it is not claimable either (``CLAIMABLE`` is queued/yielded)
    — nothing else drives it. Selected on ``compute_handle`` OR a live
    ``submit_started_at`` marker so the submit-window edge (a cancel that
    lands between claim and the handle persist) is still driven; a legacy
    blocking ``dispatch`` carries neither and stays out, exactly as it
    stays out of ``_polling_jobs``."""
    with store.pool.connection() as conn:
        from precis.workers.executors import ssh_recovery

        runs = jobapi.runs(
            conn,
            jobapi.Where(
                executor=_EXECUTOR_NAME,
                job_type=watched_jobs(_EXECUTOR_NAME),
                states=[_CANCEL_REQUESTED],
                target_host=node,
            ),
            order="oldest",
        )
        jobs = []
        for run in sorted(runs, key=lambda run: run.id):
            fresh = jobapi.try_hold(conn, run.id)
            if (
                fresh is None
                or fresh.state != _CANCEL_REQUESTED
                or fresh.target_host != node
                or ssh_recovery.pending(fresh)
                or not fresh.launch_outstanding
            ):
                continue
            fresh = _watch_grant(conn, fresh)
            if fresh is None:
                continue
            meta = _run_meta(fresh)
            meta["_watch_only"] = _takeover_watch_only(conn, fresh)
            jobs.append(
                (fresh.id, (fresh.data or {}).get("title") or fresh.job_type, meta)
            )
        conn.commit()
        return jobs


def _owns_dispatch(
    conn: Any, ctx: DispatchContext, *, state: str | None = None, starting: bool = False
) -> bool:
    """Check the captured dispatch and its debit before acting on a snapshot.

    Always release this transaction before crossing into a plugin that may
    itself write through the context. Recheck on the actual write transaction.
    """
    # A busy poll can retry on the next pass. A fresh submit must wait
    # for the row, otherwise it could disappear until the lease expires.
    lock = jobapi.hold if starting or state is None else jobapi.try_hold
    run = lock(conn, ctx.ref_id)
    if run is None or (state is not None and run.state != state):
        return False
    if starting and run.launch_outstanding:
        return False
    return claim_holds.current(
        conn, ctx.ref_id, run_state.proof(claim_holds.captured(ctx.meta))
    )


def _can_drive(ctx: DispatchContext, state: str) -> bool:
    """Use a short transaction for the pre-plugin check."""
    with ctx.store.pool.connection() as conn:
        return _owns_dispatch(conn, ctx, state=state)


def _tracked_exit(conn: Any, number: int) -> bool | None:
    """Check the persisted process group while holding its run.

    Return None for a plugin-managed handle. A stop hook, elapsed grace or
    permission denial cannot establish exit for a claim-backed native child.
    """
    run = jobrun.get(conn, number)
    if run is None or not run.child_outstanding:
        return None
    handle = run.handle
    group = _detached_pgid(handle)
    if group is None:
        return False
    reason = _detached_identity_reason(handle)
    # A changed leader stamp rules out signalling. It does not show
    # whether other members of the original group are still alive.
    if reason in {"boot-id-mismatch", "group-unavailable"}:
        return True
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


def _prepare_tracked_stop(
    conn: Any, ctx: DispatchContext, handle: Any
) -> signal.Signals | None:
    """Renew the debit and select a signal. Only delivery can consume it."""
    meta, number = ctx.meta, ctx.ref_id
    grant = run_state.proof(claim_holds.captured(meta))
    if not claim_holds.renew(
        conn, number, grant, timedelta(seconds=_lease_seconds(meta))
    ):
        return None
    if _detached_identity_reason(handle) is not None:
        return None
    term = meta.get("cancel_term_at")
    if term is None:
        return signal.SIGTERM
    try:
        if time.time() - float(term) < _CANCEL_KILL_GRACE_S:
            return None
    except (TypeError, ValueError):
        pass
    return None if meta.get("cancel_kill_at") else signal.SIGKILL


def _tracked_stop_due(
    conn: Any, ctx: DispatchContext, handle: Any, stamp: str, state: str
) -> bool:
    """Re-check claim, handle, child, stamp, request and identity under the lock."""
    if not _owns_dispatch(conn, ctx, state=state):
        return False
    fresh = jobrun.get(conn, ctx.ref_id)
    if fresh is None or fresh.handle != handle or not fresh.child_outstanding:
        return False
    data = fresh.data or {}
    if data.get(stamp) is not None:
        return False
    if (
        state == _RUNNING
        and not data.get("kill_requested")
        and (fresh.deadline is None or time.time() <= fresh.deadline.timestamp())
    ):
        return False
    return _detached_identity_reason(handle) is None


def _signal_tracked_stop(
    ctx: DispatchContext,
    handle: Any,
    spec: JobTypeSpec | None,
    sig: signal.Signals,
    *,
    state: str = _RUNNING,
) -> None:
    """Record a delivered signal under the current claim. Let missed stops retry."""
    group = _detached_pgid(handle)
    if group is None:
        return
    hook = spec.kill if sig == signal.SIGTERM and spec is not None else None
    stamp = "cancel_term_at" if sig == signal.SIGTERM else "cancel_kill_at"
    try:
        with ctx.store.pool.connection() as conn:
            if not _tracked_stop_due(conn, ctx, handle, stamp, state):
                return
            if hook is None:
                os.killpg(group, sig)
            _set_meta(conn, ctx.ref_id, **{stamp: time.time()})
            if state == _CANCEL_REQUESTED:
                action = (
                    "plugin stop requested"
                    if hook
                    else f"{sig.name} to process group {group}"
                )
                _append_chunk(
                    ctx.store,
                    ctx.ref_id,
                    _JOB_EVENT_KIND,
                    f"runner: cancel requested — {action}",
                    conn=conn,
                )
        # A plugin may borrow the pool. As for cancellation, its first
        # attempt starts the grace even if it cannot deliver the stop.
        if hook is not None:
            hook(ctx, handle)
    except Exception:
        log.warning(
            "ssh_node: stop failed for job %d, still watching",
            ctx.ref_id,
            exc_info=True,
        )


def _cancel_terminalize(
    ctx: DispatchContext,
    *,
    summary: str,
    released: bool = False,
    skip_reason: str | None = None,
) -> bool:
    """Write ``STATUS:cancelled`` for a cancel-driven job — the
    ``_kill_and_terminalize`` write shape minus the failure: event chunk,
    optional orphan-skip / handle-release stamps, the status, then the
    plugin's ``release`` hook (leases/grants, never process signals).
    No failure bubble: a cancel is not a failure (``claude_docker._skip``
    precedent). Return False if this grant is no longer current."""
    store, ref_id = ctx.store, ctx.ref_id
    with store.pool.connection() as conn:
        if not _owns_dispatch(conn, ctx, state=_CANCEL_REQUESTED):
            return False
        exited = _tracked_exit(conn, ref_id)
        if exited is False:
            return False
        if exited:
            released = True
        _append_chunk(store, ref_id, _JOB_EVENT_KIND, summary, conn=conn)
        if skip_reason is not None:
            _set_meta(
                conn,
                ref_id,
                detached_orphan_skipped={
                    "at": datetime.now(UTC).isoformat(),
                    "reason": skip_reason,
                },
            )
        if released:
            jobrun.handle_close(conn, ref_id)
        if not run_state.finish(
            store, ref_id, _CANCELLED, grant=claim_holds.captured(ctx.meta), conn=conn
        ):
            conn.rollback()
            return False
        conn.commit()
    _release_job(ctx)
    return True


def _cancel_unverifiable(
    ctx: DispatchContext, spec: JobTypeSpec | None, handle: Any, reason: str
) -> bool:
    """The child cannot be signalled — follow its real outcome (gr572654).

    Blindly cancelling the record while the child ran on was the worst of
    both: a ``land_slice`` ship landed on main while the job already read
    ``cancelled``, so land-notify never fired and the todo stayed open.
    When the plugin can still observe the child (``spec.poll``), hold
    ``cancel_requested`` and let the poll drive the real terminal outcome
    each pass — the status it writes is the truth (a finished ship is a
    land, not a cancel). ``meta.deadline`` — minted once at the wall bound
    when absent — stays the COMPUTE's bound, not the record's: crossing it
    is stamped once (``meta.cancel_follow_overdue``) but never fakes a
    terminal status, since a ship past its bound still lands and still
    needs its post-steps. The follow ends early only when the identity
    failure itself proves the child is gone
    (:data:`_CANCEL_DEAD_CHILD_REASONS`) and the poll has no outcome to
    record. With no ``poll`` hook the blind cancel is all there is."""
    if not _can_drive(ctx, _CANCEL_REQUESTED):
        return False
    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    if spec is None or spec.poll is None:
        return _cancel_terminalize(
            ctx,
            summary=f"runner: cancel requested — handle unverifiable "
            f"({reason}); no poll to follow — cancelled without signalling",
            skip_reason=reason,
        )
    now = time.time()
    deadline = meta.get("deadline")
    writes: dict[str, Any] = {}
    if deadline is None:
        # Keep the bound the submit stamp leaves — the compute's nominal
        # wall, and the baseline the overdue note below reads.
        deadline = now + _wall_bound_seconds(meta, spec)
    if not meta.get("cancel_follow"):
        writes["cancel_follow"] = reason
    if writes or meta.get("deadline") is None:
        with store.pool.connection() as conn:
            if not _owns_dispatch(conn, ctx, state=_CANCEL_REQUESTED):
                return False
            if meta.get("deadline") is None:
                if not jobrun.deadline(
                    conn,
                    ref_id,
                    datetime.fromtimestamp(deadline, UTC),
                    run_state.proof(claim_holds.captured(meta)),
                ):
                    log.info(
                        "ssh_node: lease of job %d lost during cancel follow", ref_id
                    )
                    return False
            _set_meta(conn, ref_id, **writes)
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: cancel requested — handle unverifiable ({reason}); "
                "the child cannot be signalled — holding cancel_requested "
                "and following its real outcome via the plugin's poll",
                conn=conn,
            )
            conn.commit()
    if _poll_plugin(ctx, spec, handle):
        return True
    if reason in _CANCEL_DEAD_CHILD_REASONS:
        return _cancel_terminalize(
            ctx,
            summary=f"runner: cancel requested — handle unverifiable "
            f"({reason}): the recorded child is gone and the poll found "
            "no outcome to follow — cancelled",
            skip_reason=reason,
        )
    try:
        past = deadline is not None and now > float(deadline)
    except (TypeError, ValueError):
        past = True  # an unreadable bound reads as crossed
    if past and not meta.get("cancel_follow_overdue"):
        with store.pool.connection() as conn:
            if not _owns_dispatch(conn, ctx, state=_CANCEL_REQUESTED):
                return False
            _set_meta(
                conn,
                ref_id,
                cancel_follow_overdue={
                    "at": datetime.now(UTC).isoformat(),
                    "deadline": deadline,
                },
            )
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                "runner: meta.deadline passed while the child cannot be "
                "signalled — still following its real outcome; the row "
                "stays cancel_requested rather than writing a fake cancel",
                conn=conn,
            )
            conn.commit()
    return False


def _cancel_one(ctx: DispatchContext) -> bool:
    """Drive one ``STATUS:cancel_requested`` detached job toward cancelled.

    First sight (no ``meta.cancel_term_at``): stop the compute — the
    job_type's ``kill`` hook when it declares one (the plugin's own stop:
    land_slice/run_slice SIGTERM the process group, run_slice also revokes
    its grant), else a direct ``SIGTERM`` to a verified ``pgid`` — stamp
    ``meta.cancel_term_at`` and return ``False``. Later ticks re-validate
    the handle identity exactly like ``_kill_and_terminalize``: a gone
    group finalizes at once; a live verified group gets ``SIGKILL`` after
    ``_CANCEL_KILL_GRACE_S`` (``meta.cancel_kill_at``), and a native child remains charged until exit.
    Legacy untracked jobs retain their bounded grace. An unverifiable handle fails closed — never signalled — but
    the record does not fake a cancel: when the plugin can still observe
    the child (``spec.poll``) the row holds ``cancel_requested`` and the
    poll drives the real terminal outcome for as long as the child runs —
    ``meta.deadline`` bounds the compute, never the record
    (:func:`_cancel_unverifiable`, gr572654). On the signalled path
    ``spec.poll`` never runs, so a ``land_slice`` cancel never reaches its
    green-path cleanup: the worktree and branch stay for forensics
    (gr567620). Returns ``True`` once the row is terminal."""
    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    tracked = False
    with store.pool.connection() as conn:
        # Listing a cancel never extends it. Renew when actually driving
        # the stop, even if the child survives the grace or poll raises.
        if not _owns_dispatch(conn, ctx, state=_CANCEL_REQUESTED):
            return False
        if not claim_holds.renew(
            conn,
            ref_id,
            run_state.proof(claim_holds.captured(meta)),
            timedelta(seconds=_lease_seconds(meta)),
        ):
            return False
        active = jobrun.get(conn, ref_id)
        tracked = active is not None and active.child_outstanding
    job_type_name = meta.get("job_type")
    spec = get_job_type(str(job_type_name)) if job_type_name else None
    handle = meta.get("compute_handle")

    if handle is None:
        # The submit-intent window (gr191673): no handle was ever
        # persisted, so there is nothing to signal — a detached compute
        # may still be out there; say so, cancel anyway.
        note = (
            f"submit outcome unknown (submit_started_at="
            f"{meta.get('submit_started_at')}) — a detached compute may be "
            "orphaned on the target node"
            if meta.get("submit_started_at")
            else "no compute_handle"
        )
        return _cancel_terminalize(
            ctx,
            summary=f"runner: cancel requested — {note}; cancelled",
        )

    # A parked handle (``not_before`` — land_slice's deferral) names no
    # process: nothing to signal, cancel is a status write.
    if isinstance(handle, dict) and handle.get("not_before"):
        return _cancel_terminalize(
            ctx,
            summary="runner: cancel requested — parked handle names no "
            "process; cancelled",
            released=True,
        )

    process_handle = isinstance(handle, dict)
    now = time.time()
    term_at = meta.get("cancel_term_at")

    if term_at is None:
        # First sight of the cancel: stop the compute, stamp the TERM.
        # Same fail-closed identity gate as _kill_and_terminalize: every
        # dict handle must validate the actual pgid before any signal;
        # non-dict handles are the plugin's own kill protocol.
        skip_reason = _detached_identity_reason(handle) if process_handle else None
        if process_handle and skip_reason is None and not _detached_group_alive(handle):
            skip_reason = "group-unavailable"
        if skip_reason is not None and skip_reason != "group-unavailable":
            return _cancel_unverifiable(ctx, spec, handle, skip_reason)
        if skip_reason == "group-unavailable":
            return _cancel_terminalize(
                ctx,
                summary="runner: cancel requested — process group already "
                "gone; cancelled",
                released=True,
            )
        if tracked and process_handle:
            _signal_tracked_stop(
                ctx, handle, spec, signal.SIGTERM, state=_CANCEL_REQUESTED
            )
            return False
        how = "nothing to signal"
        signal_error: str | None = None
        if spec is not None and spec.kill is not None:
            how = f"{spec.name} kill hook"
            try:
                spec.kill(ctx, handle)
            except Exception as exc:
                log.warning(
                    "ssh_node: cancel kill(handle=%r) of job %d raised",
                    handle,
                    ref_id,
                    exc_info=True,
                )
                signal_error = f"{type(exc).__name__}: {exc}"
        elif process_handle:
            pgid = _detached_pgid(handle)
            if pgid is not None:
                how = f"SIGTERM to process group {pgid}"
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except OSError as exc:
                    signal_error = f"{type(exc).__name__}: {exc}"
        outcome = f"signalled via {how}"
        if signal_error is not None:
            outcome = f"via {how} FAILED: {signal_error}"
        with store.pool.connection() as conn:
            if not _owns_dispatch(conn, ctx, state=_CANCEL_REQUESTED):
                return False
            _set_meta(conn, ref_id, cancel_term_at=now)
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: cancel requested — stop {outcome} (handle {handle!r})",
                conn=conn,
            )
            conn.commit()
        return False

    # TERM already sent on an earlier pass: re-validate, escalate or
    # finish. An unreadable stamp never parks the cancel forever.
    try:
        term_ago = now - float(term_at)
    except (TypeError, ValueError):
        term_ago = _CANCEL_KILL_GRACE_S

    if process_handle:
        reason = _detached_identity_reason(handle)
        if reason is not None and reason != "group-unavailable":
            # Identity broke mid-cancel (pid recycled, /proc unreadable):
            # fail closed — never signal an unverified group. The TERM
            # already went out; follow the child's real outcome when the
            # plugin can still observe it (gr572654).
            return _cancel_unverifiable(ctx, spec, handle, reason)
        if reason == "group-unavailable" or not _detached_group_alive(handle):
            return _cancel_terminalize(
                ctx,
                summary="runner: cancelled — process group gone after TERM",
                released=True,
            )
        if term_ago >= _CANCEL_KILL_GRACE_S:
            kill_at = meta.get("cancel_kill_at")
            if kill_at is None:
                if tracked:
                    _signal_tracked_stop(
                        ctx, handle, spec, signal.SIGKILL, state=_CANCEL_REQUESTED
                    )
                    return False
                pgid = _detached_pgid(handle)
                kill_error = ""
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except OSError as exc:
                        kill_error = f" — FAILED: {type(exc).__name__}: {exc}"
                with store.pool.connection() as conn:
                    if not _owns_dispatch(conn, ctx, state=_CANCEL_REQUESTED):
                        return False
                    _set_meta(conn, ref_id, cancel_kill_at=now)
                    _append_chunk(
                        store,
                        ref_id,
                        _JOB_EVENT_KIND,
                        f"runner: cancel requested — SIGKILL to process "
                        f"group {pgid} after {_CANCEL_KILL_GRACE_S:.0f}s "
                        f"grace{kill_error}",
                        conn=conn,
                    )
                    conn.commit()
                return False
            try:
                kill_ago = now - float(kill_at)
            except (TypeError, ValueError):
                kill_ago = _CANCEL_KILL_GRACE_S
            if kill_ago >= _CANCEL_KILL_GRACE_S:
                return _cancel_terminalize(
                    ctx,
                    summary="runner: cancelled — process group survived "
                    "SIGKILL (uninterruptible?); handle released",
                    released=True,
                )
        return False

    # Opaque handle: the plugin's kill hook was the only lever — once the
    # TERM grace has passed there is nothing more to wait for.
    if term_ago >= _CANCEL_KILL_GRACE_S:
        return _cancel_terminalize(
            ctx,
            summary="runner: cancelled — plugin stop did not confirm exit "
            "within the grace; handle released",
            released=True,
        )
    return False


def _legacy_deadline_owned(run: jobapi.Run, handle: Any) -> bool:
    """Check ownership using the run already locked for its deadline."""
    node = os.environ.get("PRECIS_NODE")
    if node is None:
        return False
    return (
        run.executor == _EXECUTOR_NAME
        and run.target_host == node
        and run.handle == handle
        and run.handle_open
        and run.state == _RUNNING
    )


def _release_job(ctx: DispatchContext) -> None:
    """Release non-process resources after commit, even if kill was unsafe."""
    spec = get_job_type(str(ctx.meta.get("job_type") or ""))
    if spec is None or spec.release is None:
        return
    try:
        spec.release(ctx, ctx.meta.get("compute_handle"))
    except Exception:  # pragma: no cover — cleanup must not kill the pass
        log.warning("ssh_node: release of job %d raised", ctx.ref_id, exc_info=True)


def _kill_and_terminalize(
    ctx: DispatchContext,
    handle: Any,
    spec: Any,
    *,
    swept_tag: str,
    summary: str,
    failure_class: str | None = None,
    polled_alive: bool = False,
) -> bool:
    """Shared terminalize-via-kill path for both the wall-clock deadline and
    the §B-2 operator ``kill_requested`` backstop: call the job_type's
    optional ``spec.kill``, then a terminal ``STATUS`` + the given
    a swept marker and a notification to the parent.

    Takes the caller's already-built :class:`DispatchContext` (``_poll_one``
    mints one per polled row) rather than the raw ``(store, ref_id, title,
    meta)`` cluster.

    ``failure_class`` (optional) is stamped on ``meta.failure_class`` with
    ``summary`` as ``meta.error``, so a deadline kill (``"timeout"``) can be
    counted from meta without reading each job's event log. A deadline
    kill (``swept_tag`` ``"wall-timeout"``/``"deadline"``) also merges the
    job_type's :attr:`~precis.workers.job_types.JobTypeSpec.deadline_kill_meta`
    — its distinct timed-out verdict — into the same write, and that same
    declaration switches the terminal write from ``STATUS:failed`` to
    ``STATUS:timed-out`` (:data:`_common.TIMED_OUT`, td648501): a job_type
    carrying a timed-out verdict exposes it as the job's status, so the
    card renders ``status: timed-out``; a deadline kill of any other type
    still lands ``STATUS:failed``. ``polled_alive``
    is same-call evidence for the legacy deadline exception only: it still
    requires a locked running row owned by this node. Returns False on
    lock contention without changing the row; True after terminalization."""
    from precis.utils.job_bubble import bubble_job_failure

    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    released = False
    # Opaque handles belong to other plugins' own kill protocols. Every
    # dict must validate the actual pgid before any process kill.
    # A parked handle (``not_before``) has no process: nothing to verify.
    process_handle = isinstance(handle, dict) and not handle.get("not_before")
    skip_reason = _detached_identity_reason(handle) if process_handle else None
    fresh = None
    with ExitStack() as stack:
        conn = stack.enter_context(store.pool.connection())
        if not _owns_dispatch(conn, ctx, state=_RUNNING):
            return False
        if swept_tag == "killed-by-operator":
            # A natural exit may race a withdrawal. The pass snapshot alone
            # cannot justify overriding the result of the next normal poll.
            current = jobapi.try_hold(conn, ref_id)
            if current is None or not (current.data or {}).get("kill_requested"):
                return False
        if swept_tag in {"wall-timeout", "deadline"}:
            # Serialize the kill decision with put(mode='extend')
            # (td627156): the deadline that tripped came from the
            # pass-start ``_polling_jobs`` snapshot, so an extension that
            # committed after it is invisible there. Re-read under the
            # row lock the extension writes hold — an in-flight extend
            # is skipped, deferring to the next pass's fresh
            # snapshot; one queued behind us sees the terminal row and
            # skips. A deadline still past proceeds to the kill; one now
            # in the future defers instead of killing live compute. An
            # absent deadline proceeds unchanged — the kill path is only
            # reached with one stamped.
            fresh = jobapi.try_hold(conn, ref_id)
            if fresh is None or (
                fresh.deadline is not None and time.time() <= fresh.deadline.timestamp()
            ):
                conn.rollback()
                return False
        if (
            skip_reason == "missing-identity"
            and swept_tag in {"wall-timeout", "deadline"}
            and polled_alive
            and fresh is not None
        ):
            if _legacy_deadline_owned(fresh, handle):
                # This fact is local to _poll_one's current call, never persisted
                # in meta or accepted by terminal-orphan/poison/operator paths.
                skip_reason = None
        if process_handle and skip_reason is None and not _detached_group_alive(handle):
            skip_reason = "group-unavailable"
        exited = _tracked_exit(conn, ref_id)
        if exited is False:
            sig = _prepare_tracked_stop(conn, ctx, handle)
            if sig is not None:
                # The hook and its ownership check both need the pool.
                # Commit and return our connection before invoking either.
                stack.close()
                _signal_tracked_stop(ctx, handle, spec, sig)
            return False
        if exited:
            released = True
        elif skip_reason is None and spec.kill is not None:
            try:
                spec.kill(ctx, handle)
                released = True
            except Exception:  # pragma: no cover — defensive
                log.warning(
                    "ssh_node: kill(handle=%r) of job %d raised",
                    handle,
                    ref_id,
                    exc_info=True,
                )
        _append_chunk(store, ref_id, _JOB_EVENT_KIND, summary, conn=conn)
        _set_meta(conn, ref_id, swept_tag=swept_tag)
        if skip_reason is not None:
            _set_meta(
                conn,
                ref_id,
                detached_orphan_skipped={
                    "at": datetime.now(UTC).isoformat(),
                    "reason": skip_reason,
                },
            )
        if released:
            jobrun.handle_close(conn, ref_id)
        # The job_type's distinct timed-out verdict (gr647914,
        # td648501): a wall-deadline kill of a spec declaring
        # ``deadline_kill_meta`` (``land_slice``) lands the meta marks
        # AND the ``STATUS:timed-out`` terminal — the card renders
        # ``status: timed-out`` — while any other kill keeps
        # ``STATUS:failed``. ``land_slice`` marks the kill attempt-free
        # and caps the re-land lane, so the plan tick parks the slice at
        # the re-land ask — never a gate failure, never a silent
        # re-land of a possibly half-landed branch. Merged here,
        # inside the kill transaction: ``spec.kill``'s own
        # ``ctx.set_meta`` would block on the row lock this path
        # holds.
        deadline_verdict = (
            failure_class is not None
            and swept_tag in {"wall-timeout", "deadline"}
            and getattr(spec, "deadline_kill_meta", None) is not None
        )
        if failure_class is not None:
            marks: dict[str, Any] = {
                "failure_class": failure_class,
            }
            if deadline_verdict:
                marks.update(getattr(spec, "deadline_kill_meta", None) or {})
            _set_meta(conn, ref_id, **marks)
        if not run_state.finish(
            store,
            ref_id,
            _TIMED_OUT if deadline_verdict else _FAILED,
            error=(summary if failure_class is not None else None),
            conn=conn,
            grant=claim_holds.captured(meta),
        ):
            conn.rollback()
            return False
        conn.commit()
    bubble_job_failure(store, ref_id)
    _release_job(ctx)
    if (released or skip_reason == "group-unavailable") and getattr(
        spec, "reap", None
    ) is not None:
        try:
            spec.reap(ctx, handle)
        except Exception:  # pragma: no cover — defensive
            log.warning(
                "ssh_node: reap(handle=%r) of job %d raised",
                handle,
                ref_id,
                exc_info=True,
            )
    return True


def _settle_job_holds(ctx: DispatchContext, terminal: bool) -> None:
    """The job owns its launches' admission holds, not the worker that
    launched them (gr762788). Whichever worker polls the job now, a
    re-adopter included, releases the holds of children provably gone at
    once; a running job's live ones are renewed. A terminal job's
    possibly-live holds are not: this host's heartbeat
    (:func:`admission.reap_gone_job_child_holds`) refunds a named child's
    once its group is gone, the TTL if the host never comes back
    (td764135); :func:`admission.reclaim_settled_job_holds` only an
    unnamed one, once the job has been terminal for the orphan reaper's
    grace."""
    admission.tend_job_holds(ctx.store, ctx.ref_id, renew=not terminal)


def _drop_gone_job(ctx: DispatchContext, work: str) -> None:
    """Stop following a missing run without signalling its remote process."""
    log.info("ssh_node: job %d is gone; dropped %s", ctx.ref_id, work)
    _release_job(ctx)
    _settle_job_holds(ctx, True)


def _poll_one(ctx: DispatchContext) -> bool:
    """Poll one in-flight detached job (:func:`_poll_step`), then settle
    its spawn holds on the outcome (:func:`_settle_job_holds`)."""
    terminal = _poll_step(ctx)
    _settle_job_holds(ctx, terminal)
    return terminal


def _poll_plugin(ctx: DispatchContext, spec: JobTypeSpec, handle: Any) -> bool:
    """Keep a launch veto pending, outside plugins' launch-failure handlers."""
    from precis.workers import compute_launch

    original = deepcopy(handle) if ctx.watch_only else None
    original_released = bool(ctx.meta.get("compute_handle_released"))
    with compute_launch.watch_only(ctx.watch_only, ctx.meta.get("deadline")):
        try:
            assert spec.poll is not None
            return bool(spec.poll(ctx, handle))
        except compute_launch.Blocked:
            # Helpers check before replacing launch artifacts. Preserve the
            # completed process/park so an unblocked pass retries its transition.
            ctx.set_meta(
                compute_handle=original,
                compute_handle_released=original_released,
            )
            return False


def _poll_step(ctx: DispatchContext) -> bool:
    """Poll one in-flight detached job via its job_type's ``poll``.

    Returns ``True`` once the plugin has driven the job to a terminal
    ``STATUS`` (via ``ctx`` — this function does nothing further, OR this
    function drove it terminal itself via the kill checks below);
    ``False`` while still running, normally renewing the lease here
    (``poll`` itself must not touch it). A busy legacy deadline row instead
    returns False without writes, so a later pass can retry the kill.

    Takes the caller's already-built :class:`DispatchContext` (the pass
    loop mints one per polled row) rather than the raw ``(store, ref_id,
    title, meta)`` cluster, and hands the SAME context on to
    :func:`_kill_and_terminalize` / ``spec.poll`` instead of rebuilding."""
    if not _can_drive(ctx, _RUNNING):
        return False
    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    job_type_name = meta.get("job_type")
    spec = get_job_type(str(job_type_name)) if job_type_name else None
    handle = meta.get("compute_handle")
    if spec is None or spec.poll is None or handle is None:
        # Shouldn't happen — ``compute_handle`` is only ever stamped right
        # after a successful ``spec.submit`` call, for a job_type that (by
        # definition, to have reached submit) had ``spec.poll`` set too.
        # Defensive INFRA-fail rather than polling nothing forever.
        _record_failure(
            store,
            ref_id,
            "runner: in-flight job has no resolvable poll() (missing "
            "job_type / plugin / compute_handle) — cannot continue polling",
            gripe_rollback=None,
            grant=claim_holds.captured(meta),
            failure_class="infra",
        )
        return True

    # §B-2 operator kill backstop (`precis jobs kill`) — takes precedence
    # over the wall-clock deadline below (an operator kill is deliberate;
    # honor it even if the deadline hasn't tripped yet). Same terminal path
    # as a deadline kill, just a different swept tag/summary.
    kill_requested = meta.get("kill_requested")
    if kill_requested:
        note = kill_requested.get("note") if isinstance(kill_requested, dict) else None
        summary = (
            f"runner: killed by operator ({note})"
            if note
            else "runner: killed by operator"
        )
        return _kill_and_terminalize(
            ctx,
            handle,
            spec,
            swept_tag="killed-by-operator",
            summary=summary,
        )

    # §H piece 2: a never-completing ``poll`` would otherwise renew the
    # lease forever below — with the sweeper's wall-clock retirement (§H
    # piece 6) there is no OTHER termination path for a detached submit/
    # poll job_type. Past ``meta.deadline``, terminalize here (legacy
    # process handles first need a fresh live poll) — let the plugin stop the
    # compute first (``spec.kill``, optional; mirrors ``claude_docker``'s
    # own wall-clock deadline kill in ``_poll_job``).
    deadline = meta.get("deadline")
    if deadline is not None and time.time() > float(deadline):
        polled_alive = False
        node = os.environ.get("PRECIS_NODE")
        if (
            _detached_identity_reason(handle) == "missing-identity"
            and node is not None
            and claim_holds.target_node(meta) == node
        ):
            # Legacy handles already running at deploy have no identity.
            # Only a fresh owning-executor poll may authorize their deadline
            # kill; a terminal poll finishes normally and needs no kill.
            if _poll_plugin(ctx, spec, handle):
                return True
            polled_alive = _detached_group_alive(handle)
        terminal = _kill_and_terminalize(
            ctx,
            handle,
            spec,
            swept_tag="wall-timeout",
            summary=f"runner: killed at wall-clock deadline (handle {handle!r})",
            failure_class="timeout",
            polled_alive=polled_alive,
        )
        if not terminal:
            # A skipped lock and a missing run both defer the kill. Only
            # a missing run ends polling and releases local resources.
            with store.pool.connection() as conn:
                run = jobapi.get(conn, ref_id)
            if run is None:
                log.info("ssh_node: job %d is gone; dropped deadline poll", ref_id)
                _release_job(ctx)
                return True
        return terminal

    terminal = _poll_plugin(ctx, spec, handle)
    if not terminal:
        # This host is the job's target, so the session-log mtime it can
        # stat is real freshness — persist it for the unpinned
        # ``factory_rescue_tick`` to judge on any host (td639132).
        stamp = _handle_log_mtime(handle)
        with store.pool.connection() as conn:
            mine = claim_holds.renew(
                conn,
                ref_id,
                run_state.proof(claim_holds.captured(meta)),
                timedelta(seconds=_lease_seconds(meta)),
            )
            if mine and stamp is not None:
                _set_meta(conn, ref_id, log_fresh_at=stamp.isoformat())
            if not mine:
                log.info("ssh_node: lease of job %d lost mid-poll", ref_id)
            conn.commit()
    return terminal


def _pin_to_submitting_node(conn: Any, ref_id: int, handle: Any) -> bool:
    """Pin an un-pinned job to the node that just launched its compute.

    The handle names a process and a scratch dir on THIS host, so only this
    host can poll it. Left un-pinned, ``_polling_jobs`` on a ``PRECIS_NODE``
    worker never selects it (a NULL pin is claimable by any node but polled
    by none) and any node can reclaim it: 542535/542536 finished in two
    minutes and failed on the crash-loop guard three hours later, results
    uncollected. A node-less worker polls the NULL pin and needs nothing.

    Returns True only when THIS call set the pin: an already-pinned job or
    a node-less worker returns False, so the caller knows whether the pin
    is temporary until a handle is persisted."""
    node = os.environ.get("PRECIS_NODE")
    if node is None or handle is None:
        return False
    return jobrun.pin(conn, ref_id, node, was=None)


def _persist_detached_handle(
    conn: Any,
    ref_id: int,
    meta: dict[str, Any],
    spec: JobTypeSpec | None,
    handle: Any,
) -> bool:
    """Persist a detached compute's handle + wall-clock deadline under
    the row lock — the post-``submit`` write shared with the
    mid-submit-crash reconcile's re-adoption (gr708457).

    §H piece 2: stamp a wall-clock kill deadline alongside the handle —
    see ``_deadline_epoch`` / ``_poll_one``'s docstrings for why a
    detached submit/poll job otherwise has no termination path at all.
    The bound is computed from a FRESH meta read under the row lock:
    put(mode='extend') bumps params.resources.wall_seconds under the
    same lock (td627156), so an extension committed between the claim
    snapshot and this stamp is already priced in — and one landing after
    bumps the stamped deadline itself. Returns False when the run is gone;
    a superseded submit attempt still leaves the newer attempt alone.
    On runs, the deadline and handle are stored under the same holder check."""
    fresh = jobapi.hold(conn, ref_id)
    if fresh is None:
        return False
    if (fresh.data or {}).get("submit_attempt") != meta.get("submit_attempt"):
        return True
    grant = run_state.proof(claim_holds.captured(meta))
    if not claim_holds.current(conn, ref_id, grant):
        return False
    # A lease can still expire between writes. Never commit a partial
    # handle/deadline pair on a refused write.
    with conn.transaction() as savepoint:
        until = _deadline_epoch(jobapi.run_meta(fresh), spec)
        deadline = datetime.fromtimestamp(until, UTC)
        if not jobrun.deadline(conn, ref_id, deadline, grant):
            raise psycopg.Rollback(savepoint)
        if not jobrun.handle_set(conn, ref_id, grant, handle):
            raise psycopg.Rollback(savepoint)
        _set_meta(
            conn,
            ref_id,
            submit_started_at=None,
            submit_attempt=None,
            submit_interrupted=None,
            submit_host=None,
        )
        _pin_to_submitting_node(conn, ref_id, handle)
        return True
    return False


def _submit_marker(data: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(
        data.get(key) for key in ("submit_attempt", "submit_started_at", "submit_host")
    )


def _still_reconciling(
    conn: Any, ctx: DispatchContext, marker: tuple[Any, ...]
) -> bool:
    """Hold only for the check or write, never across the plugin observation."""
    grant = claim_holds.captured(ctx.meta)
    run = jobrun.hold(conn, ctx.ref_id)
    return (
        grant is not None
        and run is not None
        and run.state == _RUNNING
        and run.launch_outstanding
        and not run.handle_open
        and _submit_marker(run.data or {}) == marker
        and _submit_marker(ctx.meta) == marker
        and claim_holds.current(conn, ctx.ref_id, run_state.proof(grant))
    )


def _reconcile_mid_submit(
    store: Store, ref_id: int, title: str, meta: dict[str, Any]
) -> str:
    """Settle a reclaimed submit-window crash (gr708457).

    The row carries ``submit_started_at`` but no ``compute_handle`` —
    the prior worker generation died inside ``submit()``. Let the
    job_type's ``reconcile`` hook judge its own launch evidence before
    the gripe-standing loud failure: a provable handle is re-adopted
    (``"adopted"`` — poll resumes, the compute runs once), a provably
    un-launched submit clears the marker (``"resubmit"`` — the caller
    falls through to a fresh ``_run_one``), and anything else keeps the
    loud gr191673 failure (``"failed"`` — an orphan is reported, never
    duplicated).
    """
    ctx = _build_dispatch_context(store, ref_id, title, meta)
    marker = _submit_marker(meta)
    with store.pool.connection() as conn:
        if not _still_reconciling(conn, ctx, marker):
            return "failed"
    spec = get_job_type(str(meta.get("job_type") or ""))
    verdict: Any = None
    if spec is not None and spec.reconcile is not None:
        try:
            from precis.workers import compute_launch

            with compute_launch.watch_only(True, meta.get("deadline")):
                verdict = spec.reconcile(replace(ctx, watch_only=True))
        except Exception:
            # A reconciler that cannot answer is no reconciler — the
            # fail-loud path below stands.
            log.warning("ssh_node: reconcile of job %d raised", ref_id, exc_info=True)
    if isinstance(verdict, Reconcile) and verdict.handle is not None:
        handle = verdict.handle
        # A recovered pid must never acquire a fresh process identity here.
        # A completed launch can resume poll even at the attempt cap.
        with store.pool.connection() as conn:
            if not _still_reconciling(conn, ctx, marker):
                return "failed"
            if not _persist_detached_handle(conn, ref_id, meta, spec, handle):
                conn.rollback()
                if jobapi.get(conn, ref_id) is not None:
                    return "failed"
                _drop_gone_job(
                    replace(ctx, meta={**meta, "compute_handle": handle}),
                    "recovered submit",
                )
                return "failed"
            adopted_run = jobapi.get(conn, ref_id)
            fresh = None if adopted_run is None else (_run_meta(adopted_run),)
            if fresh is None:
                conn.rollback()
                _drop_gone_job(
                    replace(ctx, meta={**meta, "compute_handle": handle}),
                    "recovered submit",
                )
                return "failed"
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                f"runner: recovered detached compute after a mid-submit "
                f"crash (compute_handle {handle!r} re-derived by "
                "reconcile) — resuming poll, not resubmitting (gr708457)",
                conn=conn,
            )
            conn.commit()
        return "adopted"
    if isinstance(verdict, Reconcile) and not verdict.launched:
        # Provably no detached compute exists — the marker lied about a
        # launch that never happened; clear it and let the caller run
        # the submit for real.
        with store.pool.connection() as conn:
            if not _still_reconciling(conn, ctx, marker):
                return "failed"
            _set_meta(
                conn,
                ref_id,
                submit_started_at=None,
                submit_attempt=None,
                submit_host=None,
            )
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                "runner: prior submit provably never launched — clearing "
                "the intent marker and resubmitting (gr708457)",
                conn=conn,
            )
            conn.commit()
        return "resubmit"
    # gr191673: the compute may or may not be running, and there is no
    # handle to adopt or kill. Re-submitting is exactly the
    # double-launch the marker exists to prevent — fail loudly instead;
    # the event chunk is the pointer for finding the orphan.
    with store.pool.connection() as conn:
        if not _still_reconciling(conn, ctx, marker):
            return "failed"
        _record_failure(
            store,
            ref_id,
            "submit outcome unknown: worker died between "
            "submit() and the compute_handle persist "
            f"(submit_started_at={meta.get('submit_started_at')})"
            " — a detached compute may be orphaned on the "
            "target node; not resubmitting (gr191673)",
            gripe_rollback=None,
            grant=claim_holds.captured(meta),
            failure_class="infra",
            conn=conn,
        )
        # Native retries start with fresh data. Retain the uncertain launch as
        # evidence on this attempt. Only the old layout reuses the same row.
        conn.commit()
    return "failed"


def _run_one(ctx: DispatchContext) -> bool:
    """Dispatch one claimed job — detached submit (§H piece 4, preferred)
    when the job_type exposes ``submit``/``poll``, else the legacy
    blocking ``dispatch`` (deprecated, gr187627).

    Takes the caller's already-built :class:`DispatchContext` (the pass
    loop mints one per freshly-claimed row) rather than the raw ``(store,
    ref_id, title, meta)`` cluster."""
    store, ref_id, meta = ctx.store, ctx.ref_id, ctx.meta
    job_type_name = meta.get("job_type")
    if not job_type_name:
        _record_failure(
            store,
            ref_id,
            "missing meta.job_type",
            gripe_rollback=None,
            grant=claim_holds.captured(meta),
            failure_class="infra",
        )
        return False
    spec = get_job_type(str(job_type_name))
    if spec is None:
        _record_failure(
            store,
            ref_id,
            f"unknown job_type {job_type_name!r}; known: {known_job_types()}",
            gripe_rollback=None,
            grant=claim_holds.captured(meta),
            failure_class="infra",
        )
        return False

    # Cooperative cancel before doing remote work.
    with store.pool.connection() as conn:
        if not _owns_dispatch(conn, ctx):
            return False
        if _is_cancel_requested(conn, ref_id):
            _append_chunk(
                store,
                ref_id,
                _JOB_EVENT_KIND,
                "runner: cancel requested before run",
                conn=conn,
            )
            if not run_state.finish(
                store, ref_id, _CANCELLED, grant=claim_holds.captured(meta), conn=conn
            ):
                conn.rollback()
                return False
            conn.commit()
            return False

    if spec.submit is not None and spec.poll is not None:
        # gr191673: commit a submit-INTENT marker before launching the
        # detached compute. A worker crash between ``submit()`` and the
        # handle-persist tx below leaves STATUS:running with no
        # ``compute_handle`` — invisible to ``_polling_jobs`` — and the
        # reclaim used to re-enter here and launch a SECOND compute
        # while the first leaked. With the marker committed first, the
        # reclaim path can tell "never submitted" (safe to run) from
        # "submit outcome unknown" (fail loudly, never blind-resubmit).
        intent = {
            "submit_started_at": time.time(),
            "submit_attempt": uuid4().hex,
            "submit_host": admission.local_host(),
        }
        pinned_here = False
        with store.pool.connection() as conn:
            if not _owns_dispatch(conn, ctx, state=_RUNNING, starting=True):
                return False
            _set_meta(conn, ref_id, **intent)
            if spec.reconcile is not None or isinstance(
                meta.get("footprint_req"), dict
            ):
                pinned_here = _pin_to_submitting_node(conn, ref_id, intent)
            conn.commit()
        meta.update(intent, temporary_submit_pin=pinned_here)
        try:
            handle = spec.submit(ctx, spec)
        except BaseException:
            # Keep the intent if a child may already exist. Only a
            # proved non-launch can go through normal failure settlement.
            with store.pool.connection() as conn:
                run = jobapi.hold(conn, ref_id)
                if (
                    run is not None
                    and _owns_dispatch(conn, ctx)
                    and (run.data or {}).get("submit_attempt")
                    == intent["submit_attempt"]
                ):
                    if run.child_outstanding:
                        _set_meta(
                            conn,
                            ref_id,
                            submit_interrupted=intent["submit_attempt"],
                        )
                        _append_chunk(
                            store,
                            ref_id,
                            _JOB_EVENT_KIND,
                            "Submit interrupted after launch. Awaiting child recovery.",
                            conn=conn,
                        )
                        conn.commit()
                        raise
                    _set_meta(
                        conn,
                        ref_id,
                        submit_started_at=None,
                        submit_attempt=None,
                        submit_host=None,
                    )
                    if pinned_here:
                        jobrun.pin(
                            conn, ref_id, None, was=os.environ.get("PRECIS_NODE")
                        )
                conn.commit()
            raise
        if isinstance(handle, dict):
            # gr572654: the launch record must name its process — every
            # detached gate fails closed on an anonymous handle.
            _stamp_handle_identity(handle)
        with store.pool.connection() as conn:
            present = _persist_detached_handle(conn, ref_id, meta, spec, handle)
            conn.commit()
        if not present:
            with store.pool.connection() as conn:
                if jobapi.get(conn, ref_id) is not None:
                    # A superseded worker cannot release its successor's job.
                    return False
        if not present:
            _drop_gone_job(
                replace(ctx, meta={**meta, "compute_handle": handle}), "detached submit"
            )
        return False

    if spec.dispatch is None:
        _record_failure(
            store,
            ref_id,
            f"job_type {spec.name!r} has no submit/poll or dispatch; "
            "ssh_node runs plugin dispatchers only",
            gripe_rollback=None,
            grant=claim_holds.captured(meta),
            failure_class="infra",
        )
        return False

    if spec.name not in _warned_legacy_job_types:
        _warned_legacy_job_types.add(spec.name)
        log.warning(
            "ssh_node: job_type %r uses the legacy blocking `dispatch` "
            "(deprecated, gr187627) — it will occupy this worker's whole "
            "pass rotation for the run's duration (heartbeats/nursery/"
            "sweeper stall alongside it); migrate to submit/poll "
            "(precis.workers.job_types.JobTypeSpec) when able",
            spec.name,
        )

    return _dispatch_bounded(ctx, spec)


def _dispatch_bounded(ctx: DispatchContext, spec: Any) -> bool:
    """Run the legacy blocking ``spec.dispatch`` under an outer wall-clock
    bound (gr336604). Without it a hung dispatch (no submit/poll, nothing
    observing ``kill_requested``) holds the worker pass for hours.

    The dispatch runs on a daemon thread; on expiry the job is failed
    (``failure_class="timeout"``) and the pass moves on. A Python thread
    cannot be killed, and a legacy dispatch has no handle for
    ``spec.kill``, so the hung thread (and any remote process it spawned)
    is abandoned, not reaped — the log line names the job so an operator
    can find the orphan. A dispatch that must be killable runs its compute
    through :func:`precis.workers.child_compute.run_in_child` with its own
    cap below this bound (``hexfold_relax``, gr506395): the child is killed
    and confirmed gone before the dispatch terminalizes the job, so this
    outer bound never fires on it.

    Returns ``True`` if the dispatch timed out and the job was failed here,
    ``False`` if it finished (or raised, which propagates) in time."""
    import dataclasses
    import threading

    bound = _wall_bound_seconds(ctx.meta, spec)
    outcome: dict[str, BaseException] = {}
    abandoned = threading.Event()

    def _warn_ignored(name: str) -> None:
        log.warning(
            "ssh_node: job %d: abandoned dispatch thread called ctx.%s "
            "after the wall-clock bound fired; ignored (gr336604)",
            ctx.ref_id,
            name,
        )

    def _guard(name: str, fn: Any, blocked: Any = None) -> Any:
        def _wrapped(*a: Any, **k: Any) -> Any:
            if abandoned.is_set():
                _warn_ignored(name)
                return blocked
            return fn(*a, **k)

        return _wrapped

    # Closures each open their own pool connection (see
    # ``_build_dispatch_context``), so the thread shares no connection or
    # transaction with the pass loop; the guard only silences job writes
    # once the bound has fired. ``ctx.store`` itself is deliberately NOT
    # guarded: a plugin writing through the raw store handle bypasses this.
    from precis.workers.executors._context import DispatchContext as _Ctx

    class _GuardedCtx(_Ctx):
        def spawn_child(self, *a: Any, **k: Any) -> Any:
            if abandoned.is_set():
                _warn_ignored("spawn_child")
                return None
            return super().spawn_child(*a, **k)

    gctx = _GuardedCtx(
        **{
            **{f.name: getattr(ctx, f.name) for f in dataclasses.fields(ctx)},
            "set_status": _guard("set_status", ctx.set_status),
            "append_chunk": _guard("append_chunk", ctx.append_chunk),
            "set_meta": _guard("set_meta", ctx.set_meta),
            "record_failure": _guard("record_failure", ctx.record_failure),
            "renew_lease": (
                _guard("renew_lease", ctx.renew_lease, blocked=False)
                if ctx.renew_lease is not None
                else None
            ),
        }
    )

    def _target() -> None:
        # gr595536: bind the dispatch thread — the footprint segment
        # baselines on the thread running the job (this lane's
        # submit/poll arm stays unbound: the compute is remote).
        job_footprint.bind(ctx.ref_id)
        try:
            spec.dispatch(gctx, spec)
        except BaseException as exc:  # re-raised in the caller below
            outcome["exc"] = exc
        finally:
            job_footprint.unbind()

    worker = threading.Thread(
        target=_target, name=f"ssh_node-dispatch-{ctx.ref_id}", daemon=True
    )
    worker.start()
    worker.join(bound)
    # Set BEFORE re-checking liveness: a thread finishing in the gap is
    # then treated as finished, and one still running can no longer write.
    abandoned.set()
    if worker.is_alive():
        with ctx.store.pool.connection() as conn:
            run = jobapi.get(conn, ctx.ref_id)
        if run is None:
            _drop_gone_job(ctx, "bounded dispatch")
            return False
        if run.state is not None and run.state != _RUNNING:
            # Reached a terminal state itself just before the guard closed.
            return False
        reason = (
            f"runner: blocking dispatch of job_type {spec.name!r} exceeded "
            f"its {bound}s wall-clock bound (gr336604) — failing the job; "
            "the dispatch thread and any remote process it started are NOT "
            "killed (legacy dispatch has no kill handle) and may be orphaned"
        )
        log.error("ssh_node: job %d: %s", ctx.ref_id, reason)
        _record_failure(
            ctx.store,
            ctx.ref_id,
            reason,
            gripe_rollback=None,
            grant=claim_holds.captured(ctx.meta),
            failure_class="timeout",
        )
        return True
    if "exc" in outcome:
        raise outcome["exc"]
    return False


__all__ = ["run_ssh_node_pass"]
