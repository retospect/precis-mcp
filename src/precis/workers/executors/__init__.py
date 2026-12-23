"""Executors — runner classes for `job` work.

Job types declare work, executors run it. At submit time the dispatcher
checks the job type's `COMPATIBLE_EXECUTORS` and verifies that the chosen
executor's `PROVIDES` covers the job type's `REQUIRES`.

The lanes
---------
* ``claude_inproc`` — spawns ``claude -p`` as a subprocess of the
  worker; the planner-coroutine lane (``plan_tick``, ``fix_gripe``, the
  cast composes). Claiming is gateway-only in practice (needs OAuth +
  ``PRECIS_MCP_CONFIG``) while minting is cluster-wide — the SPOF the
  nursery's ``dispatch-stall`` detector watches (gripe 55748).
* ``coordinator`` — the yield/resume executor for long-running
  coordinator job_types; usually dispatches child jobs rather than
  computing itself. Runs on every ``system`` worker unconditionally, so a
  job_type that DOES need a host capability in-line (``quest_tick``'s
  claude CLI call) is gated dynamically per host at claim time
  (``claim_executor_jobs(check_job_type_requires=True)`` in
  ``_common.py``), not by static pass registration like ``claude_inproc``.
  Serial passes claim one job immediately before dispatch, not a batch:
  waiting jobs must not burn leases or appear running. The 120s default
  pass budget is checked before each claim and cooperatively between
  dispatch units (``survey_extract`` chunks); a unit finishes its writes
  before checkpointing, so the budget may overrun by one unit.
* ``ssh_node`` — runs a job's plugin on a (possibly remote) compute
  node. A job_type exposing ``spec.submit``/``spec.poll`` runs DETACHED:
  ``submit`` launches (nohup / ``docker run -d`` / sbatch) and returns a
  handle persisted to ``meta.compute_handle``; each pass polls in-flight
  handles — a cheap status check + lease renewal (plus the session-log
  mtime stamp ``meta.log_fresh_at`` the unpinned stall watchdog reads
  cluster-wide, td639132), never a multi-hour block. A legacy blocking
  ``spec.dispatch`` still works but logs a
  deprecation naming gr187627 (a blocking call starved a worker's whole
  rotation long enough to trip host-dark). A reclaimed row that already
  carries a handle is re-adopted, never re-submitted. With only a submit
  intent, the plugin reconciles the attempt on the submitting host before
  the crash-loop guard. Verified live adoption refunds the reclaim. A
  recovered exit resumes poll even at the cap so finishing writes can run.
  Ambiguous evidence fails with an infrastructure diagnostic. A submit
  that parks clears its intent and temporary host pin in the park
  transaction, before the wake runner can issue another claim.
  Seed handles record Linux boot ID and process start ticks at launch:
  a live process-group number alone can belong to an unrelated process
  after reuse. Orphan cleanup requires matching identity, excludes legacy
  and released handles, waits 120 seconds after terminalization, and
  conditionally claims each row before killing or deleting scratch. An
  unreadable/mismatched identity is stamped skipped, with no cleanup.
  A matching identity whose group is unavailable still gets scratch reap
  after its terminal stamp: directory cleanup sends no signals. If the
  leader's proc stat vanished, only a matching boot and an ESRCH group
  probe authorize this cleanup; live or inaccessible groups keep scratch.
  Pathway cleanup confines deletion to resolved immediate temp-root children
  with the submit prefix, so a corrupt handle cannot delete unrelated files.
  The owning node applies the same check at its poison-guard transition;
  periodic reap backs up external terminalizations. Completion and successful
  executor kill mark the handle released to prevent historical-row kills.
  Legacy handles already running at deploy retain one narrow deadline kill
  path: this pass must poll the child alive and lock/recheck a running row
  pinned to this node. Lock contention uses NOWAIT and retries next pass
  without stamping or terminalizing. Orphan, poison and operator paths have
  no identity exception.
  All dict handles must name a valid pgid distinct from the worker's group.
  Poison cleanup carries its transaction-observed completion stamp through
  ``DispatchContext.completion_stamped`` so reap sees the uncommitted write.
  Poison and operator/deadline failures also call the job type's idempotent
  ``release`` hook after commit, independently of process identity: refusing
  an unsafe kill must not strand a run_slice todo lease or MCP grant.
* ``claude_docker`` — runs detached ``sandbox_run`` containers and
  re-adopts reclaimed ``meta.container`` handles by name. Dependency staging
  holds a slot throughout download and venv build. Play 35 clamps both
  container types to the reserve, including operator pins and OOM retries,
  and opens a second slot only if another full reserve fits.
* ``job_inproc`` — the generic bounded in-proc lane: one job per pass
  tick, synchronous ``dispatch(ctx, spec)``, no submit/poll, no kill
  hook. Exists for job_types that need a counted ``resource_slots``
  reservation and finish in minutes (``embed_batch`` is the first).
  The gateway drain playbook runs a release-only process. Claim rank can
  reorder the queue but cannot free a process occupied by bulk work.
  The dedicated process filters both fresh claims and stale reclaims.
* ``devin_api`` — hands a ``devin_task`` job to a cloud Devin session
  via the official REST API v3: mint with the prompt, record the
  session id, poll politely, collect the result + PR link; quota-class
  suspensions park the job and pause the lane. Ships dark behind the
  ``job_devin_api`` service_config gate; the job carries no
  prod-write credential.

Claim substrate (``_common.py``)
--------------------------------
``claim_executor_jobs`` is shared by all lanes:

* **Ordering** — ``COALESCE(prio, 5) ASC, ref_id ASC``; an all-unset
  queue is byte-identical to FIFO. ``dispatch`` mints children with the
  parent todo's prio, so urgency flows down the DAG.
* **Reservation** — a job's ``meta.requires`` (``{resource: units}``,
  or derived from its job_type spec via ``effective_requires``) is
  reserved all-or-nothing in the claim txn against ``resource_slots``;
  an unadvertised resource soft-falls back to the node-gate pin — except
  an ``llm:``-prefixed requirement, which is a HARD claim veto (only a
  host advertising that served-model slot may claim; agents follow the
  models they need). Refunded at terminal and on crash recovery.
* **Reserve mode** — ``respect_reserve=True`` (only ``ssh_node`` /
  ``claude_docker`` pass it) checks the operator reserve row live inside
  the claim txn; the light cloud lane keeps running.
* **Crash recovery, boot-epoch** — every worker mints a
  ``worker_boot_id`` at startup, advertised via
  ``host_heartbeat.meta.boot_ids``; every claim stamps
  ``meta.lease_boot_id``/``lease_host``/``lease_process``, plus
  ``lease_code`` (``<version>@<sha>`` of the claiming worker — the job
  view's ``ran_on:`` line, so a job ≠ session-container mismatch is
  visible). With
  ``reclaim_stale_running=True`` (``ssh_node``, ``claude_inproc``,
  ``claude_docker``, ``job_inproc``) a ``STATUS:running`` row is reclaimable on lease
  **expiry** or on **epoch** mismatch (the holder was provably replaced,
  e.g. a deploy bounce) — a live holder is never stolen. ``poison_guard``
  counts epoch and expiry reclaims alike: an epoch mismatch cannot
  distinguish a deploy from a job killing its worker. At the cap the job
  fails (``failure_class='infra'``); ``meta.reclaims[].why`` keeps the reason.
  These lanes are excluded from the sweeper's wall-clock backstop
  (racing it would strand results as ``failed``); ``coordinator`` has no
  reclaim path and deliberately keeps the sweeper.
* **Kill paths** — ``precis jobs kill`` stamps ``meta.kill_requested``;
  the OWNING executor's poll honors it at the next tick, the same
  terminal path as the wall-clock ``meta.deadline`` kill. Either path
  best-effort GPU-resets the node when the job's requires include
  ``gpu``.

``wake_runner`` re-queues a ``waiting_children`` parent past its
``meta.wake_deadline`` "woken-degraded" (a ``child-failed:<id>`` tag per
non-terminal child, visibility only) — closes the "blocks forever" gap of
a permanently-unschedulable child that never reaches a terminal STATUS.

Every spawned job container splices ``container_limit_flags()``
(``utils/container_limits.py``) so heavy compute stays off reserved
system cores and inside a per-task ``--memory`` cap (gr595537) — a
container does not inherit the worker's ``nice``, and a runaway job
dies under its own ceiling rather than wedging the host into swap.

The sandbox callback's ``READ_KIND_ALLOWLIST`` (``_sandbox_read_mcp``)
allows stored datasheets for PCB ``source=`` handles and refuses live DOI
health and signed image/PDF views. The dispatcher checks conversions
against the same policy. Write verbs are absent and the database uses
``agent_ro``.

Fresh claims rank score-stamped jobs past the class age threshold
(age counted inside their current class) ahead of fresher jobs in the
same class and factory band, so a stream of high dispatch scores cannot
keep an older job behind fresh peers. Jobs without a score keep the
share and deficit order. The job card uses SQL ordering and filters held builds.
Pin, capability and placement precede the global overlap lock so ineligible
hosts cannot block claims.
Fresh run_slice claims probe the same CPU/memory footprint as launch. The CPU
side is the code default per work class unless the live
``claim.footprint.<work>.cpu_milli`` override sizes it, read at claim and at
spawn; a fractional or otherwise unusable stored value falls back to the
default, and one above the ceiling clamps to it.
The probe refunds immediately because detached spawn owns the lifetime hold;
a race before spawn parks on lane wait without spending an attempt.

The job.run claim holds overlapping and sequenced builds as legacy claims
do, read on the claim connection after the overlap lock. Native finish
wakes a freed lane's waiter and refunds inside its savepoint.

Native writes check holders atomically; lane data stays separate from share_key.
Watch-only vetoes precede side effects. Restore completed handles and open state
together so verification can resume.

Memory-capped jobs requeue once with an increased memory request and a
fresh launch. Admission reserves from the new request where the host
advertises memory. A second memory kill parks the job for a parentless
``memory_triage`` job so the diagnostic run cannot complete the original
job's todo. The verdict and its follow-up share the parked job's row
lock and transaction. See `executors/_common.py::handle_memory_kill`
and `job_types/memory_triage.py::apply_verdict`.
"""

from __future__ import annotations

import os

#: Capability set each executor provides. The dispatcher checks
#: a job_type's REQUIRES against the chosen executor's PROVIDES;
#: any missing capability is reason to reject the submit.
EXECUTOR_PROVIDES: dict[str, frozenset[str]] = {
    "claude_inproc": frozenset(
        {
            "claude_bin",
            "git",
            "clones_dir",
            "claude_config_mount",
            # Planner-coroutine slice: claude_inproc forwards the
            # ``$PRECIS_MCP_CONFIG`` env into the claude subprocess
            # (--mcp-config) so the planner can call back via MCP.
            # See workers/job_types/plan_tick.py for the wiring.
            "mcp_config",
            # ``pourbaix_bulk``: pymatgen + mp_api, the ``[pourbaix]`` extra.
            # Static, like ``ssh_node``'s ``has_gpaw``: the deploy installs
            # the extra into every venv that runs this pass (the ``mcps``
            # role's shared venv and the ``precis_worker`` venv); a host
            # without it fails the job ``failure_class="config"`` at dispatch.
            "has_pourbaix",
        }
    ),
    # ``coordinator`` is the yield/resume executor for long-running
    # coordinator job_types (precis-dft's ``dft_campaign`` is the
    # first consumer). It USUALLY dispatches without computing — a
    # job_type compatible with ``coordinator`` declares
    # ``REQUIRES=frozenset()`` because the actual work happens in the
    # child jobs the coordinator spawns. ``quest_tick`` is the one
    # exception (gr335087): its LLM review/propose slice calls the
    # claude CLI directly, in-line, rather than via a spawned child —
    # so this static submit-time PROVIDES declaration includes
    # ``claude_bin`` for it. This is NOT a per-host promise (unlike
    # ``claude_inproc``'s PROVIDES, true everywhere that pass actually
    # registers — see ``registry.py``'s ``job_claude_inproc``
    # ``capability_env`` gate): ``job_coordinator`` runs on every
    # ``system`` worker regardless of whether that host has claude. The
    # per-host truth is enforced dynamically at CLAIM time instead — see
    # ``claim_executor_jobs(check_job_type_requires=True)`` /
    # ``_coordinator_capability_ok`` in ``_common.py``, which the
    # ``coordinator`` executor opts into. ``job_inproc`` opts into the
    # same gate (gr537770): a job_type whose params declare a host
    # capability (``conditional_requires`` — ``paper_pull``'s upload leg
    # needs ``upload_staging``) is held queued on hosts that don't
    # advertise it.
    "coordinator": frozenset({"claude_bin"}),
    # ``ssh_node`` runs a job's plugin ``dispatch`` on a remote node
    # (precis-dft's ``gpaw_relax`` shells out to ``ssh <gpu-node> docker
    # run …``). Phase 1: static capability set = the GPU node.
    # Host-aware PROVIDES is a later refinement (precis-minter doc).
    "ssh_node": frozenset({"has_gpaw"}),
    # ``claude_docker`` runs a ``sandbox_run`` job as a detached,
    # cgroup-capped container on an ``agent_sandbox_host`` — launch,
    # poll by name, reap. The
    # pass runs only where a ``service prio`` row lights
    # ``job_claude_docker`` (seeded at deploy for the sandbox hosts), so
    # this capability set is only *satisfiable* there; a data host without
    # podman + the OAuth token can't run it.
    "claude_docker": frozenset({"podman", "claude_oauth"}),
    # ``job_inproc`` (§F cycle a) runs a BOUNDED job_type's plugin
    # ``dispatch`` in-process, synchronously, one per pass tick — the
    # generic sibling of ``claude_inproc`` for non-claude work that also
    # wants slot reservation (``respect_reserve=True``). Empty PROVIDES:
    # the actual resource gate (``embed_batch`` needing an ``embedder``
    # slot) is the separate `resource_slots` reservation
    # (``ServiceSpec.requires`` / ``effective_requires``), not this
    # executor-capability check.
    "job_inproc": frozenset(),
    # ``devin_api`` (gr543831) hands a ``devin_task`` job to a cloud
    # Devin session via the official REST API — mint, poll, collect.
    # Detached like ``claude_docker`` but the remote handle is a
    # session id, not a container: the claiming worker needs no local
    # capability (one HTTPS client + a vault-resolved token), so
    # PROVIDES is empty. Ships dark behind the ``job_devin_api``
    # service_config gate.
    "devin_api": frozenset(),
}


#: Default executor when a `put(kind='job', ...)` call omits the
#: `executor=` field. `claude_inproc` stays the safest default;
#: the heavier lanes (`ssh_node`, `claude_docker`, …) are opt-in
#: explicitly per job.
DEFAULT_EXECUTOR = "claude_inproc"

#: Executors whose jobs cannot spend LLM budget: remote/in-process compute
#: lanes that never route through a paid LLM placement. The dispatcher's
#: global daily cost ceiling (an *LLM* budget — it sums ``llm_call_log``)
#: exempts candidates minting onto these lanes; blocking a pure-numpy
#: ``autocatpath_aggregate`` because Claude ticks burned the window starved
#: every pathway rollup for 29h (2026-08-16/17).
ZERO_LLM_EXECUTORS: frozenset[str] = frozenset({"ssh_node", "job_inproc", "devin_api"})


def is_known_executor(name: str) -> bool:
    return name in EXECUTOR_PROVIDES


def suspended_job_types() -> frozenset[str]:
    """Job types operator-suspended via ``PRECIS_SUSPENDED_JOB_TYPES``
    (comma-separated list; deploy var ``precis_suspended_job_types``).

    The operator hold switch for a compute lane: a suspended type's queued
    jobs are never claimed — fresh or reclaimed — by ``claim_executor_jobs``,
    so they wait in place until the env clears; in-flight rows are untouched
    (they poll/finish normally). Minting sites may also consult this to stop
    creating new work (``quest.compute.dispatch_autocatpath`` does). Read
    per-call, not cached, so a plist re-render + bounce takes effect on the
    next claim cycle.
    """
    raw = os.environ.get("PRECIS_SUSPENDED_JOB_TYPES", "")
    return frozenset(t.strip() for t in raw.split(",") if t.strip())


def included_job_types() -> tuple[str, ...] | None:
    """Read the comma-separated worker allowlist for fresh claims and stale reclaims.

    Pass-specific lists intersect the allowlist, and
    ``PRECIS_SUSPENDED_JOB_TYPES`` still excludes suspended types. In-flight
    work keeps polling. Unset, blank, and commas-only values return None,
    leaving claims unrestricted by this setting.
    """
    from precis.workers.services import selected

    raw = os.environ.get("PRECIS_INCLUDE_JOB_TYPES", "")
    allowed = {t.strip() for t in raw.split(",") if t.strip()}
    assignment = selected()
    if assignment is not None:
        jobs = assignment.jobs
        return tuple(sorted(jobs & allowed if allowed else jobs))
    return tuple(sorted(allowed)) or None


__all__ = [
    "DEFAULT_EXECUTOR",
    "EXECUTOR_PROVIDES",
    "ZERO_LLM_EXECUTORS",
    "included_job_types",
    "is_known_executor",
    "suspended_job_types",
]
