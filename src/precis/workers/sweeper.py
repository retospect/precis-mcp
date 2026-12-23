"""Recover worker claims and check host health."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from precis import jobapi, jobrun
from precis.alert_ids import RULES_BY_ID
from precis.alerts import (
    raise_alert,
    resolve_alert_by_fingerprint,
    resolve_quiet_alerts,
    resolve_stale_alerts,
)
from precis.store import Store
from precis.todorows import queues as todorow_queues
from precis.utils.job_bubble import bubble_job_failure
from precis.workers import sweep_runs
from precis.workers.capability_probe import LOGIN_GATED_TOKENS
from precis.workers.executors import _common as common
from precis.workers.executors._common import (
    CLAIMABLE,
    JOB_EVENT_KIND,
    PARENT_GATED_EXECUTORS,
    RELEASE_LEG_JOB_TYPES,
    advertised_by_host,
    append_chunk,
    dark_advertised_by_host,
    effective_requires,
    job_type_requires,
    parent_pause_gaps,
    placement_gap,
    placement_requires,
    set_meta,
)
from precis.workers.host_liveness import silent_hosts
from precis.workers.runner import BatchResult

if TYPE_CHECKING:
    from psycopg import Connection
_UNSCHEDULABLE_SCAN_CAP = 500
_LEASE_OWNING_EXECUTORS = frozenset({"ssh_node", "job_inproc"})
log = logging.getLogger(__name__)
_SCHEDULER_ALERT_SOURCE = RULES_BY_ID["scheduler/unschedulable:{ref_id}"].rule
_STARVED_ALERT_SOURCE = RULES_BY_ID["jobstarve/control:{executor}"].rule
_STARVED_CONTROL_MIN_ENV = "PRECIS_CONTROL_STARVED_MINUTES"
_DEFAULT_STARVED_CONTROL_MIN = 15.0


def _starved_control_minutes() -> float:
    raw = os.environ.get(_STARVED_CONTROL_MIN_ENV)
    if raw is None:
        return _DEFAULT_STARVED_CONTROL_MIN
    try:
        return max(1.0, float(raw))
    except ValueError:
        return _DEFAULT_STARVED_CONTROL_MIN


_CONTROL_ORIGINS = ("human", "agent", "recurring")


def _alert_starved_control_jobs(store: Store) -> int:
    """gr592211: warn when control-class ``job_inproc`` work starves.

    A recurring (class 2) or release-band (2.5) job's claim rank only
    helps when a pass ticks AND a slot frees — a host whose every
    job_inproc claimant sits inside a ~500s ``derived_drain`` lets those
    heartbeats queue for a full drain duration per turnover, and a full
    drain backlog starves them unboundedly (release_poll missing its
    10-minute cadence → no release cut, factory_rescue_tick late). The
    release-only gateway claimant protects release job types from bulk
    work. This alert watches queue age across the broader control class,
    using :func:`_starved_control_minutes` as its threshold. Self-resolving via
    ``resolve_stale_alerts`` on the dedicated source; returns the number
    of offenders.

    Read only claimable work on this executor, then filter the control
    classes before applying :data:`_UNSCHEDULABLE_SCAN_CAP`. Bulk work
    must not push overdue control jobs out of the scanned window.
    Queue order includes priority, so sort by waiting time alone here.
    """
    threshold_min = _starved_control_minutes()
    with store.pool.connection() as conn:
        rows = jobapi.runs(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                executor="job_inproc",
                states=CLAIMABLE,
            ),
            order="queue",
        )
    rows = sorted(
        (
            row
            for row in rows
            if row.origin in _CONTROL_ORIGINS
            or row.job_type in RELEASE_LEG_JOB_TYPES
            or (row.origin is None and row.prio <= 2)
        ),
        key=lambda row: row.queued_at,
    )[:_UNSCHEDULABLE_SCAN_CAP]
    now = datetime.now(UTC)
    offenders: list[tuple[int, str, float]] = []
    for row in rows:
        queued_since = row.queued_at
        if queued_since.tzinfo is None:
            queued_since = queued_since.replace(tzinfo=UTC)
        age_min = (now - queued_since).total_seconds() / 60.0
        if age_min < threshold_min:
            break  # oldest-first scan: everything after this is younger
        offenders.append((row.id, row.job_type or "?", round(age_min, 1)))
    fingerprint = "control:job_inproc"
    live: set[str] = set()
    if offenders:
        worst = ", ".join(f"#{rid} {jt} {age}m" for rid, jt, age in offenders[:5])
        raise_alert(
            store,
            source=_STARVED_ALERT_SOURCE,
            fingerprint=fingerprint,
            title=(
                f"{len(offenders)} control job(s) queued >"
                f"{threshold_min:.0f}m on job_inproc — lane starved "
                f"(worst: {worst})"
            ),
            detail=(
                "Recurring/release-class jobs sat claimable past the "
                f"{threshold_min:.0f}m bound. Check the eligible job_inproc "
                "claimants and the gateway's release-only worker-drain-0 "
                "unit for release jobs. Offenders: "
                + "; ".join(
                    f"job #{rid} ({jt}, queued {age}m)" for rid, jt, age in offenders
                )
            ),
            severity="warn",
            subject_ref_id=offenders[0][0],
        )
        live.add(fingerprint)
    resolve_stale_alerts(store, source=_STARVED_ALERT_SOURCE, live_fingerprints=live)
    return len(offenders)


def _stuck_job_hours() -> float:
    """Read the threshold from env, default 1.0h, floor 0.1h."""
    raw = os.environ.get("PRECIS_STUCK_JOB_HOURS")
    if raw is None:
        return 1.0
    try:
        val = float(raw)
    except ValueError:
        return 1.0
    return max(0.1, val)


@dataclass(frozen=True, slots=True)
class _Orphan:
    """One stuck-job candidate identified before the locked transition."""

    ref_id: int
    running_since: datetime
    meta: dict


def _run_reaped(
    store: Store,
    conn: Connection,
    run: jobapi.Run,
    reason: str,
    cause: str,
    **payload: object,
) -> None:
    """Keep the sweep's marks and event lines with its state transition."""
    mark = "swept:claim-orphaned" if cause == "claim-orphaned" else f"reaped:{cause}"
    set_meta(
        conn,
        run.id,
        open_tag=mark,
        **(
            {"failure_class": "infra"}
            if cause in ("dead-node-orphan", "dead-node-queued", "off-lane-pin")
            else {}
        ),
    )
    append_chunk(store, run.id, JOB_EVENT_KIND, reason, conn=conn)
    jobrun.event(
        conn,
        run.id,
        "job-swept"
        if cause == "claim-orphaned"
        else "compute-reaped"
        if cause == "dead-node-orphan"
        else "job-reaped",
        jobapi.WORKER_ACTOR,
        {"source": "sweeper", "cause": cause, **payload},
    )


def _tool_calls_retention_days() -> int:
    """Days to keep ``tool_calls`` rows before GC.

    ``PRECIS_TOOL_CALLS_RETENTION_DAYS`` (default
    :data:`precis.tool_ledger.DEFAULT_RETENTION_DAYS`). The ledger writes one
    row per ``dispatch()`` call (migration 0133) — higher volume than
    ``llm_call_log`` — so this wires :func:`precis.tool_ledger.gc` into the
    sweep the same way ``_route_log_retention_days`` does for that table."""
    from precis import tool_ledger

    raw = os.environ.get(tool_ledger.RETENTION_DAYS_ENV)
    if not raw:
        return tool_ledger.DEFAULT_RETENTION_DAYS
    try:
        return max(1, int(raw))
    except ValueError:
        return tool_ledger.DEFAULT_RETENTION_DAYS


_WORKER_LOG_GC_BATCH = 50_000
_WORKER_LOG_GC_LOCK = 0x776C6763
_WORKER_LOG_GC_SQL = (
    "DELETE FROM worker_logs WHERE log_id IN ("
    "  SELECT log_id FROM worker_logs"
    "   WHERE ts < now() - %s::interval LIMIT %s)"
)


def _worker_logs_retention_days() -> int:
    """Days to keep ``worker_logs`` rows before GC. The fleet's log sink is
    insert-only and was previously unpruned (~200 MB/day, grew past 7 GB /
    ~20M rows). ``PRECIS_WORKER_LOG_RETENTION_DAYS`` (default 30)."""
    raw = os.environ.get("PRECIS_WORKER_LOG_RETENTION_DAYS")
    if not raw:
        return 30
    try:
        return max(1, int(raw))
    except ValueError:
        return 30


def _gc_worker_logs(store: Store) -> int:
    """Prune ``worker_logs`` past the retention window, one bounded batch per
    pass. Returns rows deleted. Two guards mirror the ``route_log.gc`` fix — the
    same shape (a fleet-wide sweeper pass over a big log table):

    * **Single-flight** — a fleet advisory lock (:data:`_WORKER_LOG_GC_LOCK`);
      the sweeper runs on every host, so an unguarded DELETE would pile up.
    * **Batched** — ``LIMIT`` per pass so the first drain of a long-unpruned
      table (millions of aged rows) can't become one multi-second DELETE
      holding a lock. The ``ts`` range walks ``worker_logs_ts_idx`` (0315,
      gr573439): pruned heap space is reused by new inserts, so aged rows do
      not stay at the heap head and an unindexed ``LIMIT`` scan read most of
      the table on every pass.
    """
    days = _worker_logs_retention_days()
    with store.pool.connection() as conn:
        got = conn.execute(
            "SELECT pg_try_advisory_xact_lock(%s)", (_WORKER_LOG_GC_LOCK,)
        ).fetchone()
        if not got or not got[0]:
            return 0  # another host is already pruning — don't pile on
        cur = conn.execute(_WORKER_LOG_GC_SQL, (f"{days} days", _WORKER_LOG_GC_BATCH))
        conn.commit()
        return cur.rowcount or 0


_KIND_PROVIDER_GC_LOCK = 0x6B706763


def _kind_provider_retention_days() -> int:
    """Days to keep ``kind_provider`` rows before GC (gr452084 defect 4).

    The table is a boot-time UPSERT that nothing ever pruned; ephemeral
    containers each wrote a full ~54-row roster under a throwaway hex
    hostname, so it grew to ~107k rows for a six-machine fleet. A live
    process bumps ``last_seen`` every boot, so only genuinely-gone
    identities age out. Default 30 mirrors ``worker_logs`` retention (the
    fleet's evidence-of-a-boot floor). ``PRECIS_KIND_PROVIDER_RETENTION_DAYS``.
    """
    raw = os.environ.get("PRECIS_KIND_PROVIDER_RETENTION_DAYS")
    if not raw:
        return 30
    try:
        return max(1, int(raw))
    except ValueError:
        return 30


def _gc_kind_providers(store: Store) -> int:
    """Prune ``kind_provider`` rows past the retention window. Returns rows
    deleted. Single-flighted on a fleet advisory lock — the sweeper runs on
    every host, so an unguarded DELETE would pile up (the ``route_log.gc`` /
    ``_gc_worker_logs`` shape)."""
    with store.pool.connection() as conn:
        with conn.transaction():
            got = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s)", (_KIND_PROVIDER_GC_LOCK,)
            ).fetchone()
            if not got or not got[0]:
                return 0  # another host is already pruning — don't pile on
            return store.prune_kind_providers(
                retention_days=_kind_provider_retention_days(), conn=conn
            )


_VAULT_EVENTS_GC_LOCK = 0x76656763


def _vault_events_retention_days() -> int:
    """Days to keep ``vault.events`` rows. Deliberately long (180) — the point
    of a secret-access log is to still be there when you finally go looking,
    and unlike ``worker_logs`` each row is tiny. ``PRECIS_VAULT_EVENT_RETENTION_DAYS``."""
    raw = os.environ.get("PRECIS_VAULT_EVENT_RETENTION_DAYS")
    if not raw:
        return 180
    try:
        return max(1, int(raw))
    except ValueError:
        return 180


def _gc_vault_events(store: Store) -> int:
    """Prune ``vault.events`` past the retention window. Returns rows deleted.

    Same fleet-wide single-flight guard as the other log pruners — the sweeper
    runs on every host. Best-effort: a DB without migration 0111 has no
    ``vault.gc_events``, and an audit-retention sweep must never fail a pass
    that also does real work.
    """
    days = _vault_events_retention_days()
    try:
        with store.pool.connection() as conn:
            got = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s)", (_VAULT_EVENTS_GC_LOCK,)
            ).fetchone()
            if not got or not got[0]:
                return 0  # another host is already pruning
            row = conn.execute("SELECT vault.gc_events(%s)", (days,)).fetchone()
            conn.commit()
            return int(row[0]) if row and row[0] is not None else 0
    except Exception:
        log.debug("sweeper: vault.events GC unavailable", exc_info=True)
        return 0


def _alert_unschedulable_jobs(store: Store) -> int:
    """Alert on queued jobs no host can place (slice 6d).

    A job that requires (declares or derives) a resource, has no
    ``target_node`` pin to fall back on, and whose capability is advertised
    by NO host in ``resource_slots`` can never be reserved anywhere — it
    would sit queued forever. Raise a ``warn`` alert per such job (deduped
    by ref) so the gap is visible instead of a silent park. Pinned jobs are
    skipped: self-gating declines to reserve but the node gate still runs
    them, so they aren't stuck. Returns the alert count.

    td543917: a job_type's ``ServiceSpec.placement`` tokens (the dark-factory
    ops — ``run_slice`` needs ``repo_checkout`` + ``claude_bin`` + ``git``)
    are a check-only gate on every claim path, so the job is stuck unless
    one live host advertises ALL of them (:func:`placement_gap`); that
    applies to pinned rows too (only the pinned host is looked at).

    gr575883: a job on a parent-gated executor (``ssh_node`` /
    ``claude_docker`` / ``devin_api`` — the ``parent_not_paused`` claim
    gate) whose parent todo carries an open pause tag while NOT terminal
    is equally stuck — no claim will ever pick it up while the tag
    stands. Raise a second ``warn`` alert naming the blocking tags
    (:func:`parent_pause_gaps`, the operator-visible twin of the claim
    gate), so a parked job says WHY it waits, as ``placement_gap`` does
    for placement. A terminal parent (done / won't-do / auto-timeout)
    neither blocks the claim nor flags — the same shared predicate
    decides both.

    Also resolves any open ``scheduler`` alert whose fingerprint isn't in
    this pass's live set — the job left ``STATUS:queued`` or the capability
    got advertised — so alerts don't accumulate forever (gr254322).

    gr333205: a ``resource_slots`` row is only retracted by the retract-
    on-absent discipline inside a *running* heartbeat pass — a daemon that's
    retired outright (host decommissioned, or just stops heartbeating)
    leaves its last advertisement frozen forever, since nothing ever runs
    the retraction for it again. That fossil can silently suppress this
    exact alert (the capability still reads as "advertised somewhere"), so
    the ``advertised`` set here is filtered to hosts with a fresh
    ``host_heartbeat`` row — same ``nursery.HOST_DARK_SILENCE_MIN`` cutoff
    ``nursery._detect_host_dark`` uses to call a host dark (mirrored on the
    ``/factory`` UI's ``_STALE_AFTER_S`` = 600s "alive" cutoff), so a host
    merely quiet between heartbeats (default 60s pacing) never trips this.
    When one host covered by the nursery's host-dark alert last advertised
    the full placement gap and all other missing resources, that alert
    covers the wait. A retired host still leaves an unschedulable job.
    """
    with store.pool.connection() as conn:
        by_host = advertised_by_host(conn)
        dark_by_host = dark_advertised_by_host(conn)
        advertised = set().union(*by_host.values()) if by_host else set()
        rows = jobapi.runs(
            conn,
            jobapi.Where(job_type=common.installed_job_types(), states=CLAIMABLE),
            order="oldest",
            limit=_UNSCHEDULABLE_SCAN_CAP,
        )
        paused_parents = parent_pause_gaps(conn)
    n = 0
    live: set[str] = set()
    for run in rows:
        ref_id = run.id
        meta = {
            **(run.data or {}),
            "job_type": run.job_type,
            "executor": run.executor,
            "requires": run.requires,
            "params": {**(run.params or {}), "target_node": run.target_host},
        }
        blocking = paused_parents.get(ref_id)
        if blocking:
            fingerprint = f"parent-paused:{ref_id}"
            tags = sorted(blocking)
            raise_alert(
                store,
                source=_SCHEDULER_ALERT_SOURCE,
                fingerprint=fingerprint,
                title=f"Job #{ref_id} queued behind paused parent ({', '.join(tags)})",
                detail=(
                    f"Parent todo carries open pause tag(s) {tags} and is "
                    "not terminal, so the parent_not_paused claim gate skips "
                    f"this job on every parent-gated executor "
                    f"({', '.join(PARENT_GATED_EXECUTORS)}). Clear the tag "
                    "(or close the parent) to release it."
                ),
                severity="warn",
                subject_ref_id=ref_id,
            )
            live.add(fingerprint)
            n += 1
        requires = effective_requires(meta)
        if run.executor in ("coordinator", "job_inproc"):
            # gr335087/gr537770: a job_type's declared capability on a lane
            # that opts into the check-only claim gate
            # (``claim_executor_jobs(check_job_type_requires=True)`` —
            # ``coordinator`` and ``job_inproc``) is checked at CLAIM time,
            # not reserved via ``effective_requires``/``resource_slots``
            # (see ``_coordinator_capability_ok``'s docstring for why) — so
            # it would never trip this alert without folding it in here
            # too. ``job_type_requires`` folds in any params-conditional
            # tokens (``paper_pull``'s ``upload_staging``).
            requires = {**requires, **{tok: 1 for tok in job_type_requires(meta)}}
        # td543917: placement tokens are gated on EVERY claim path (pinned or
        # not) and must all sit on ONE live host, so a fleet that has the
        # checkout on one host and claude on another still pages.
        gap = placement_gap(meta, by_host)
        if not requires and not gap:
            continue
        unmet_set = set(gap)
        if not run.target_host:
            # Pinned → the node gate still runs the reserve-or-drop
            # ``requires``; only an unpinned row is stuck on them.
            unmet_set |= {res for res in requires if res not in advertised}
        if not unmet_set:
            continue
        pin = run.target_host
        dark_hosts = (
            [dark_by_host.get(str(pin), set())] if pin else dark_by_host.values()
        )
        if gap and any(unmet_set <= tokens for tokens in dark_hosts):
            continue
        unmet = sorted(unmet_set)
        # gr782157: a login-gated lane token reads as "binary missing"
        # when the deficit is usually a logged-out CLI — say so.
        logins = [
            f"{tok} needs {LOGIN_GATED_TOKENS[tok]}, not only the binary"
            for tok in unmet
            if tok in LOGIN_GATED_TOKENS
        ]
        requires = {**requires, **{tok: 1 for tok in placement_requires(meta)}}
        where = f"target_node={pin}" if pin else "no target_node pin"
        fingerprint = f"unschedulable:{ref_id}"
        raise_alert(
            store,
            source=_SCHEDULER_ALERT_SOURCE,
            fingerprint=fingerprint,
            title=f"Job #{ref_id} needs {', '.join(unmet)} — no host advertises it",
            detail=(
                f"requires={requires}; unmet={unmet}; {where}. "
                + (". ".join(logins) + ". " if logins else "")
                + "Provision the capability (a host must advertise it via the "
                "heartbeat probe) or the job waits forever."
            ),
            severity="warn",
            subject_ref_id=ref_id,
        )
        live.add(fingerprint)
        n += 1
    resolve_stale_alerts(store, source=_SCHEDULER_ALERT_SOURCE, live_fingerprints=live)
    return n


def run_sweeper_pass(store: Store, *, limit: int = 50) -> BatchResult:
    """Reclaim stalled worker jobs and expire operational logs."""
    if not jobapi.on_run():
        return BatchResult(handler="sweeper", claimed=0, ok=0, failed=0)
    pruned_worker_logs = _gc_worker_logs(store)
    if pruned_worker_logs:
        log.info("sweeper: GC'd %d stale worker_logs row(s)", pruned_worker_logs)
    from precis import tool_ledger

    pruned_tool_calls = tool_ledger.gc(
        store, retention_days=_tool_calls_retention_days()
    )
    if pruned_tool_calls:
        log.info("sweeper: GC'd %d stale tool_calls row(s)", pruned_tool_calls)
    pruned_vault_events = _gc_vault_events(store)
    if pruned_vault_events:
        log.info("sweeper: GC'd %d stale vault.events row(s)", pruned_vault_events)
    pruned_kind_providers = _gc_kind_providers(store)
    if pruned_kind_providers:
        log.info("sweeper: GC'd %d stale kind_provider row(s)", pruned_kind_providers)
    unschedulable = _alert_unschedulable_jobs(store)
    if unschedulable:
        log.warning(
            "sweeper: %d queued job(s) require a capability no host advertises",
            unschedulable,
        )
    starved = _alert_starved_control_jobs(store)
    if starved:
        log.warning(
            "sweeper: %d control job(s) queued >%.0fm on job_inproc — "
            "lane starved (gr592211)",
            starved,
            _starved_control_minutes(),
        )
    from precis.workers.reaper import run_claim_reaper

    reclaimed_claims = run_claim_reaper(store)
    if reclaimed_claims:
        log.warning(
            "sweeper: claim reaper reclaimed %d epoch-dead claim(s)",
            reclaimed_claims,
        )
    # Dead-node compute-lane reap (gr172886 part-b) — a DISTINCT pass from the
    # generic timeout sweep below, which excludes ``ssh_node`` entirely (see
    # ``_enumerate_orphans``). Runs every pass, fleet-wide, not gated behind
    # any dark-launch flag.
    _reap_dead_node_orphans(store, limit=limit)
    # Its queued-side, executor-agnostic complement (gr292747 follow-through):
    # a never-claimed job pinned to a dead node matches no other recovery
    # path (no lease to expire, not STATUS:running) and its idem_key blocks
    # re-mints forever. Same deadness predicate, same terminal shape.
    _reap_dead_node_queued(store, limit=limit)
    _reap_overqueued(store, limit=limit)
    # Live host, executor pass gone (gr493226): a pinned job the host-death
    # predicate above can't see, because the node still heartbeats.
    _reap_off_lane_pinned(store, limit=limit)
    # Quiet-window auto-resolve (gr500373): off-lane-pin and budget-cap alerts
    # whose probe stopped re-firing close themselves, logged with who/why.
    # Best-effort: a failure here must not skip the phases below.
    try:
        resolve_quiet_alerts(store)
    except Exception:
        log.exception("sweeper: quiet-window alert resolve failed")
    threshold_hours = _stuck_job_hours()
    candidates = _enumerate_orphans(store, threshold_hours, limit=limit)
    if not candidates:
        return BatchResult(handler="sweeper", claimed=0, ok=0, failed=0)
    n_ok = 0
    n_failed = 0
    for orphan in candidates:
        if _transition_to_failed(store, orphan, threshold_hours):
            bubble_job_failure(store, orphan.ref_id)
            n_ok += 1
            log.warning(
                "sweeper: job #%d swept (running since %s, > %.1fh)",
                orphan.ref_id,
                orphan.running_since.isoformat(),
                threshold_hours,
            )
        else:
            n_failed += 1
    return BatchResult(
        handler="sweeper",
        claimed=len(candidates),
        ok=n_ok,
        failed=n_failed,
    )


def _enumerate_orphans(
    store: Store, threshold_hours: float, *, limit: int
) -> list[_Orphan]:
    """Find timed-out runs on executors without their own lease recovery."""
    with store.pool.connection() as conn:
        now = datetime.now(UTC)
        rows = jobapi.runs(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                states=("running",),
                time="claimed_at",
                until=now - timedelta(hours=threshold_hours),
            ),
            order="oldest",
        )
    rows = [
        row
        for row in rows
        if row.executor not in _LEASE_OWNING_EXECUTORS
        and (row.lease_until is None or row.lease_until < now)
    ][:limit]
    return [
        _Orphan(
            ref_id=r.id,
            running_since=r.claimed_at,
            meta={
                **(r.data or {}),
                "job_type": r.job_type,
                "executor": r.executor,
                "params": {**(r.params or {}), "target_node": r.target_host},
            },
        )
        for r in rows
        if r.claimed_at is not None
    ]


def _dead_node_reap_grace_s() -> int:
    raw = os.environ.get("PRECIS_DEAD_NODE_REAP_GRACE_S")
    if raw is None:
        return 300
    try:
        return max(0, int(raw))
    except ValueError:
        return 300


@dataclass(frozen=True, slots=True)
class _DeadNodeOrphan:
    """One dead-node ``ssh_node`` orphan candidate, identified before the
    locked transition."""

    ref_id: int
    target_node: str
    meta: dict


def _enumerate_dead_node_orphans(
    store: Store, grace_s: int, *, limit: int
) -> list[_DeadNodeOrphan]:
    """Find expired SSH runs on hosts with no recent process or heartbeat."""
    now = datetime.now(UTC)
    with store.pool.connection() as conn:
        runs = jobapi.runs(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                states=["running"],
                executor="ssh_node",
                lease="dead",
            ),
            order="oldest",
        )
    hosts = silent_hosts(
        store, [run.target_host for run in runs if run.target_host is not None]
    )
    return [
        _DeadNodeOrphan(run.id, str(run.target_host), jobapi.run_meta(run))
        for run in runs
        if run.target_host in hosts
        and run.lease_until is not None
        and run.lease_until < now - timedelta(seconds=grace_s)
    ][:limit]


def _transition_dead_node_orphan_to_failed(
    store: Store, orphan: _DeadNodeOrphan, grace_s: int
) -> bool:
    """Recheck host silence and lease expiry before closing a stale run."""
    with store.tx() as conn:
        if orphan.target_node not in silent_hosts(store, [orphan.target_node]):
            return False
        now = datetime.now(UTC)
        reason = f"sweeper: failed dead-node orphan — target_node={orphan.target_node} provably dead (lease expired past the {grace_s}s grace and the node has no live worker or heartbeat)"
        changed = sweep_runs.close_runs(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                ids=[orphan.ref_id],
                states=["running"],
                executor="ssh_node",
                target_host=orphan.target_node,
                lease="dead",
            ),
            "failed",
            error=reason,
            limit=1,
            keep=lambda run: (
                run.lease_until is None
                or run.lease_until >= now - timedelta(seconds=grace_s)
            ),
        )
        if not changed:
            return False
        _run_reaped(
            store,
            conn,
            changed[0],
            reason,
            "dead-node-orphan",
            target_node=orphan.target_node,
        )
        return True


def _reap_dead_node_orphans(store: Store, *, limit: int) -> int:
    """Reap orphaned claims independently so one failure cannot halt the pass."""
    grace_s = _dead_node_reap_grace_s()
    candidates = _enumerate_dead_node_orphans(store, grace_s, limit=limit)
    n = 0
    for orphan in candidates:
        try:
            if _transition_dead_node_orphan_to_failed(store, orphan, grace_s):
                bubble_job_failure(store, orphan.ref_id)
                n += 1
                log.warning(
                    "sweeper: job #%d reaped (dead-node orphan, target_node=%s "
                    "provably dead — lease expired, no live executor to race)",
                    orphan.ref_id,
                    orphan.target_node,
                )
        except Exception:  # pragma: no cover - defensive
            log.warning(
                "sweeper: dead-node reap for job #%d raised",
                orphan.ref_id,
                exc_info=True,
            )
    return n


def _dead_node_queued_grace_s() -> int:
    raw = os.environ.get("PRECIS_DEAD_NODE_QUEUED_GRACE_S")
    if raw is None:
        return 600
    try:
        return max(0, int(raw))
    except ValueError:
        return 600


def _enumerate_dead_node_queued(
    store: Store, grace_s: int, *, limit: int
) -> list[_DeadNodeOrphan]:
    """Find unclaimed runs pinned to a silent host past the queue grace period."""
    with store.pool.connection() as conn:
        runs = jobapi.runs(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                states=CLAIMABLE,
                time="created_at",
                until=datetime.now(UTC) - timedelta(seconds=grace_s),
            ),
            order="oldest",
        )
    hosts = silent_hosts(
        store, [run.target_host for run in runs if run.target_host is not None]
    )
    return [
        _DeadNodeOrphan(run.id, str(run.target_host), jobapi.run_meta(run))
        for run in runs
        if run.target_host in hosts and run.lease_until is None
    ][:limit]


def _transition_dead_node_queued_to_failed(
    store: Store, orphan: _DeadNodeOrphan, grace_s: int
) -> bool:
    """Recheck the pin, host and age before failing a never-claimed run."""
    with store.tx() as conn:
        if orphan.target_node not in silent_hosts(store, [orphan.target_node]):
            return False
        reason = f"sweeper: failed dead-node queued job — pinned target_node={orphan.target_node} provably dead before any claim (queued {grace_s}s+ past grace with no live worker or heartbeat); the compute never ran"
        changed = sweep_runs.close_runs(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                ids=[orphan.ref_id],
                states=CLAIMABLE,
                target_host=orphan.target_node,
                time="created_at",
                until=datetime.now(UTC) - timedelta(seconds=grace_s),
            ),
            "failed",
            error=reason,
            limit=1,
            keep=lambda run: run.lease_until is not None,
        )
        if not changed:
            return False
        _run_reaped(
            store,
            conn,
            changed[0],
            reason,
            "dead-node-queued",
            target_node=orphan.target_node,
        )
        return True


def _reap_dead_node_queued(store: Store, *, limit: int) -> int:
    """Run the queued-pinned-to-dead-node reap pass (gr292747 follow-through).

    Per-candidate wrapped like :func:`_reap_dead_node_orphans` so one job's
    failure can never abort the rest of the sweep. Returns the count reaped.
    """
    grace_s = _dead_node_queued_grace_s()
    candidates = _enumerate_dead_node_queued(store, grace_s, limit=limit)
    n = 0
    for orphan in candidates:
        try:
            if _transition_dead_node_queued_to_failed(store, orphan, grace_s):
                bubble_job_failure(store, orphan.ref_id)
                n += 1
                log.warning(
                    "sweeper: job #%d reaped (queued, never claimed, pinned to "
                    "provably-dead target_node=%s — unclaimable by any live "
                    "worker)",
                    orphan.ref_id,
                    orphan.target_node,
                )
        except Exception:  # pragma: no cover - defensive
            log.warning(
                "sweeper: dead-node queued reap for job #%d raised",
                orphan.ref_id,
                exc_info=True,
            )
    return n


_OFF_LANE_ALERT_SOURCE = RULES_BY_ID["sweeper/off-lane-pin:{host}/{executor}"].rule
_OFF_LANE_FP_PREFIX = "off-lane-pin:"
_OFF_LANE_TAG = "reaped:off-lane-pin"
_OFF_LANE_LOOKBACK_DAYS = 7
_OFF_LANE_SILENCE_S_DEFAULT = 4 * 3600
_OFF_LANE_SILENCE_S_FLOOR = 600


def _off_lane_silence_s() -> int:
    """Seconds a node's executor pass must be silent before its pinned jobs
    are reaped (``PRECIS_OFF_LANE_PIN_SILENCE_S``, default 4h — pass-dead's
    budget; floor 10 min). The slowest healthy rotation on prod (the agent host's
    agent-profile ``precis-worker``) gapped 2.6h in a week."""
    raw = os.environ.get("PRECIS_OFF_LANE_PIN_SILENCE_S")
    try:
        return (
            max(_OFF_LANE_SILENCE_S_FLOOR, int(raw))
            if raw
            else _OFF_LANE_SILENCE_S_DEFAULT
        )
    except ValueError:
        return _OFF_LANE_SILENCE_S_DEFAULT


def executor_pass_handler(executor: str) -> str:
    """The ``worker_logs`` handler of ``executor``'s drain pass:
    ``ssh_node`` → ``job_ssh_node``; ``job_inproc`` is already its own."""
    return executor if executor.startswith("job_") else f"job_{executor}"


@dataclass(frozen=True, slots=True)
class _LaneSighting:
    """The newest cycle of one executor's pass on one node."""

    last_seen: datetime
    process: str | None
    silent: bool


def _lane_sighting(
    conn: Connection, node: str, executor: str, silence_s: int
) -> _LaneSighting | None:
    """Newest ``executor`` pass cycle on ``node`` inside the lookback, or
    ``None`` when the node never ran it. ``runner.run_loop`` logs every
    registered pass every cycle, idle or not, so silence means the pass is
    gone from that node (or its rotation is blocked)."""
    row = conn.execute(
        """
        SELECT ts, process, ts < now() - make_interval(secs => %(silence)s)
          FROM worker_logs
         WHERE host = %(node)s
           AND payload->>'handler' = %(handler)s
           AND ts > now() - make_interval(days => %(lookback)s)
         ORDER BY ts DESC
         LIMIT 1
        """,
        {
            "node": node,
            "handler": executor_pass_handler(executor),
            "silence": silence_s,
            "lookback": _OFF_LANE_LOOKBACK_DAYS,
        },
    ).fetchone()
    if row is None:
        return None
    return _LaneSighting(last_seen=row[0], process=row[1], silent=bool(row[2]))


def _queue_ttl_job_types() -> dict[str, int]:
    """Return the queue time limits set by the installed providers."""
    from precis.workers.job_types import get_job_type, known_job_types

    out: dict[str, int] = {}
    for name in known_job_types():
        spec = get_job_type(name)
        if spec is None or spec.queue_ttl_exempt or not spec.queue_ttl_s:
            continue
        out[name] = int(spec.queue_ttl_s)
    return out


def _reap_overqueued(store: Store, *, limit: int) -> int:
    """Fail eligible runs that exceeded their provider's queue time limit."""
    ttls = _queue_ttl_job_types()
    if not ttls:
        return 0
    n = 0
    now = datetime.now(UTC)
    with store.tx() as conn:
        for job_type, ttl in sorted(ttls.items()):
            reason = f"sweeper: failed queued run — past job_type queue_ttl_s {ttl}s"
            changed = sweep_runs.close_runs(
                conn,
                jobapi.Where(
                    states=["queued"],
                    job_type=job_type,
                    time="queued_at",
                    until=now - timedelta(seconds=ttl),
                ),
                "failed",
                error=reason,
                limit=max(0, limit - n),
            )
            for run in changed:
                _run_reaped(store, conn, run, reason, "overqueued", queue_ttl_s=ttl)
                log.info(
                    "sweeper: job #%d failed (overqueued, jt=%s)", run.id, job_type
                )
            n += len(changed)
    return n


def _off_lane_since(
    conn: Connection, node: str, executor: str, silence_s: int
) -> datetime | None:
    """When ``node`` last ran ``executor``'s pass, if it has since left the
    lane; ``None`` when it is in the lane, never was, or is busy.

    Busy: a job leased to the same ``(host, process)`` still holds a live
    lease. A legacy blocking ``dispatch`` occupies that worker's whole
    rotation, so its pass goes silent for the run's duration while the
    node is working, not gone.
    """
    seen = _lane_sighting(conn, node, executor, silence_s)
    if seen is None or not seen.silent:
        return None
    rows = jobapi.runs(
        conn,
        jobapi.Where(
            # Any live lease proves the process is busy, even if this
            # sweeper cannot run its provider.
            states=("running",),
            holder_host=node,
            holder_process=seen.process,
        ),
    )
    now = datetime.now(UTC)
    busy = any(
        run.claimed_by is not None
        and run.claimed_by.process == seen.process
        and run.lease_until is not None
        and run.lease_until > now
        for run in rows
    )
    return None if busy else seen.last_seen


def retired_lane_nodes(
    store: Store, nodes: Sequence[str], executor: str = "ssh_node"
) -> dict[str, str]:
    """The subset of ``nodes`` whose ``executor`` lane is retired, with why.

    Placement's view of the lane state the off-lane reap already uses, so a
    job is never minted onto a node the sweeper would fail it on: a node is
    retired when ``service_config`` switches its ``job_<executor>`` pass off
    (host row or ``'*'``, prio 0), or when :func:`_off_lane_since` finds it
    ran the pass within the week and has since gone silent. A node with no
    history is not retired: it never proved it was in the lane.
    """
    handler = executor_pass_handler(executor)
    silence_s = _off_lane_silence_s()
    out: dict[str, str] = {}
    with store.pool.connection() as conn:
        off_rows = conn.execute(
            "SELECT host FROM service_config WHERE service = %s AND prio = 0",
            (handler,),
        ).fetchall()
        switched_off = {str(r[0]) for r in off_rows}
        for node in nodes:
            if node in switched_off or "*" in switched_off:
                out[node] = f"{handler} is switched off in service_config"
                continue
            since = _off_lane_since(conn, node, executor, silence_s)
            if since is not None:
                out[node] = (
                    f"no {handler} pass has run there since {since:%Y-%m-%dT%H:%MZ}"
                )
    return out


@dataclass(frozen=True, slots=True)
class _PinnedJob:
    """One off-lane candidate, identified before the locked transition."""

    ref_id: int
    status: str
    target_node: str
    executor: str
    meta: dict


def _off_lane_reason(job: _PinnedJob, since: datetime, silence_s: int) -> str:
    handler = executor_pass_handler(job.executor)
    age_h = (datetime.now(UTC) - since).total_seconds() / 3600.0
    reason = (
        f"unclaimable: pinned to target_node={job.target_node}, which has left "
        f"the {job.executor} lane: no {handler} pass has run there since "
        f"{since.astimezone(UTC):%Y-%m-%dT%H:%MZ} ({age_h:.1f}h, budget "
        f"{silence_s / 3600:.1f}h) and every claim path node-gates on the pin. "
        "Failed as infra so the bounded retry re-derives the pin (gr493226)."
    )
    handle = job.meta.get("compute_handle")
    if job.status == "running" and handle:
        reason += (
            f" A detached compute (compute_handle={handle!r}) may still be "
            f"running on {job.target_node}."
        )
    return reason


def _transition_off_lane_to_failed(
    store: Store, job: _PinnedJob, *, silence_s: int, running_grace_s: int
) -> datetime | None:
    """Recheck the executor, pin and grace period before closing a stalled run."""
    with store.tx() as conn:
        since = _off_lane_since(conn, job.target_node, job.executor, silence_s)
        if since is None:
            return None
        now = datetime.now(UTC)
        reason = _off_lane_reason(job, since, silence_s)

        def keep(run: jobapi.Run) -> bool:
            return not (
                (
                    run.state in CLAIMABLE
                    and run.created_at
                    < now - timedelta(seconds=_dead_node_queued_grace_s())
                )
                or (
                    run.state == "running"
                    and run.executor in _LEASE_OWNING_EXECUTORS
                    and run.lease_until is not None
                    and run.lease_until < now - timedelta(seconds=running_grace_s)
                )
            )

        changed = sweep_runs.close_runs(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                ids=[job.ref_id],
                states=[job.status],
                target_host=job.target_node,
                executor=job.executor,
            ),
            "failed",
            error=reason,
            limit=1,
            keep=keep,
        )
        if not changed:
            return None
        _run_reaped(
            store,
            conn,
            changed[0],
            reason,
            "off-lane-pin",
            target_node=job.target_node,
            executor=job.executor,
            pass_last_seen=since.isoformat(),
        )
        return since


def _raise_off_lane_alert(
    store: Store, node: str, executor: str, since: datetime, job_ids: list[int]
) -> None:
    handler = executor_pass_handler(executor)
    shown = ", ".join(f"#{i}" for i in job_ids[:10])
    if len(job_ids) > 10:
        shown += f" (+{len(job_ids) - 10} more)"
    raise_alert(
        store,
        source=_OFF_LANE_ALERT_SOURCE,
        fingerprint=f"{_OFF_LANE_FP_PREFIX}{node}/{executor}",
        title=f"Jobs pinned to {node} failed: it left the {executor} lane",
        detail=(
            f"pinned to a node outside its lane: {handler} last ran on {node} at "
            f"{since.astimezone(UTC):%Y-%m-%dT%H:%MZ}, so nothing there can claim "
            f"{executor} work. Failed as infra: {shown}. Restore the node's "
            "compute worker or move the pin; resolves once the pass runs there."
        ),
        severity="warn",
        subject_ref_id=job_ids[0],
        extra_meta={"target_node": node, "executor": executor},
    )


def _resolve_rejoined_off_lane_alerts(store: Store, silence_s: int) -> int:
    """Resolve open off-lane alerts whose node runs the pass again."""
    rejoined: list[str] = []
    with store.pool.connection() as conn:
        rows = todorow_queues.open_alert_fingerprints(
            conn,
            source=_OFF_LANE_ALERT_SOURCE,
            fingerprint_pattern=f"{_OFF_LANE_FP_PREFIX}%",
        )
        for (fp,) in rows:
            node, _, executor = str(fp)[len(_OFF_LANE_FP_PREFIX) :].rpartition("/")
            seen = _lane_sighting(conn, node, executor, silence_s)
            if seen is not None and not seen.silent:
                rejoined.append(str(fp))
    for fp in rejoined:
        resolve_alert_by_fingerprint(
            store, source=_OFF_LANE_ALERT_SOURCE, fingerprint=fp, resolved_by="sweeper"
        )
    return len(rejoined)


def _reap_off_lane_pinned(store: Store, *, limit: int) -> int:
    """Recover runs pinned to a live node that has stopped running their executor."""
    silence_s = _off_lane_silence_s()
    running_grace_s = _dead_node_reap_grace_s()
    queued_grace_s = _dead_node_queued_grace_s()
    with store.pool.connection() as conn:
        now = datetime.now(UTC)
        by: tuple[jobapi.By, ...] = ("target_host", "executor")
        # Every lane that can hold a candidate; the grace of a running job's
        # lease is applied per job below.
        waiting = jobapi.count(
            conn,
            jobapi.Where(
                job_type=common.installed_job_types(),
                states=CLAIMABLE,
                time="created_at",
                until=now - timedelta(seconds=queued_grace_s),
            ),
            by=by,
        )
        running = jobapi.count(
            conn,
            jobapi.Where(job_type=common.installed_job_types(), states=("running",)),
            by=by,
        )
        pairs = sorted(
            {
                (str(group.key[0]), str(group.key[1]))
                for group in (
                    *waiting,
                    *(g for g in running if g.key[1] in _LEASE_OWNING_EXECUTORS),
                )
                if group.n and group.key[0] is not None and group.key[1] is not None
            }
        )
        off = [
            (node, ex)
            for node, ex in pairs
            if _off_lane_since(conn, node, ex, silence_s) is not None
        ]
        rows: list[jobapi.Run] = []
        for node, executor in off:
            candidates = jobapi.runs(
                conn,
                jobapi.Where(
                    job_type=common.installed_job_types(),
                    target_host=node,
                    executor=executor,
                    states=(*CLAIMABLE, "running"),
                ),
                order="oldest",
            )
            rows.extend(
                run
                for run in candidates
                if (
                    (
                        run.state in CLAIMABLE
                        and run.created_at < now - timedelta(seconds=queued_grace_s)
                    )
                    or (
                        run.state == "running"
                        and run.executor in _LEASE_OWNING_EXECUTORS
                        and run.lease_until is not None
                        and run.lease_until < now - timedelta(seconds=running_grace_s)
                    )
                )
            )
    reaped: dict[tuple[str, str], tuple[datetime, list[int]]] = {}
    for run in sorted(rows, key=lambda run: run.id)[:limit]:
        job = _PinnedJob(
            ref_id=run.id,
            status=run.state,
            target_node=str(run.target_host),
            executor=run.executor,
            meta={
                **(run.data or {}),
                "job_type": run.job_type,
                "params": {**(run.params or {}), "target_node": run.target_host},
                "compute_handle": run.handle,
            },
        )
        try:
            since = _transition_off_lane_to_failed(
                store, job, silence_s=silence_s, running_grace_s=running_grace_s
            )
        except Exception:  # pragma: no cover - defensive
            log.warning(
                "sweeper: off-lane reap for job #%d raised", job.ref_id, exc_info=True
            )
            continue
        if since is None:
            continue
        bubble_job_failure(store, job.ref_id)
        log.warning(
            "sweeper: job #%d reaped (%s, pinned to %s which left the %s lane — "
            "pass last ran %s)",
            job.ref_id,
            job.status,
            job.target_node,
            job.executor,
            since.isoformat(),
        )
        reaped.setdefault((job.target_node, job.executor), (since, []))[1].append(
            job.ref_id
        )
    for (node, executor), (since, ids) in reaped.items():
        _raise_off_lane_alert(store, node, executor, since, ids)
    _resolve_rejoined_off_lane_alerts(store, silence_s)
    return sum(len(ids) for _, ids in reaped.values())


def _transition_to_failed(
    store: Store, orphan: _Orphan, threshold_hours: float
) -> bool:
    """Close the timed-out run only if it is still eligible under lock."""
    status = "failed"
    with store.tx() as conn:
        now = datetime.now(UTC)
        reason = f"sweeper: {status} claim-orphaned job — running since {orphan.running_since.isoformat()} past the {threshold_hours:g}h threshold with a dead lease"
        changed = sweep_runs.fail_dead_leases(
            conn,
            now=now,
            limit=1,
            error=reason,
            state=status,
            where=jobapi.Where(
                job_type=common.installed_job_types(),
                ids=[orphan.ref_id],
                states=["running"],
                lease="dead",
                time="claimed_at",
                until=now - timedelta(hours=threshold_hours),
            ),
            keep=lambda run: run.executor in _LEASE_OWNING_EXECUTORS,
        )
        if not changed:
            return False
        _run_reaped(
            store,
            conn,
            changed[0],
            reason,
            "claim-orphaned",
            running_since=orphan.running_since.isoformat(),
            swept_at=now.isoformat(),
            threshold_hours=threshold_hours,
            status=status,
        )
        return True
