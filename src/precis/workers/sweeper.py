"""Stuck-job sweeper — recovers jobs orphaned by a dead claimer.

A ``kind='job'`` row stuck ``STATUS:running`` past :data:`STUCK_JOB_HOURS`
(env ``PRECIS_STUCK_JOB_HOURS``, default 1.0h, floor 0.1h — raise for
legitimately long opus passes, whose planner guardrails already cap
per-tick wall-clock/cost) with ``meta.lease_until`` null or expired is an
orphan: its claimer is presumed dead, leaving the parent todo's
``child_job_succeeded`` auto_check silently stuck. Same lease predicate
:func:`claim_executor_jobs` (``executors/_common.py``) uses for reclaim,
so a live lease is never swept out from under its worker.

**Exclusion.** ``ssh_node``/``claude_inproc``/``claude_docker``/
``job_inproc`` opt into ``reclaim_stale_running`` (boot-epoch + expiry
self-heal, no external timeout needed) and :func:`_enumerate_orphans`
excludes their rows.
``coordinator`` does NOT opt in (no reclaim path of its own) — this
wall-clock sweep is its only crash recovery. ``_reap_dead_node_orphans``
is the narrower complement for ``ssh_node``: fires only when
``meta.params.target_node`` is *provably dead* (no live executor left to
race), terminalizing like the executor's own poison-guard
(``STATUS:failed`` + ``meta.failure_class='infra'`` +
``bubble_job_failure``), tagged ``reaped:dead-node-orphan`` — distinct
from ``swept:claim-orphaned`` (below) and ``reaped:reboot-orphan``
(``quest/loop.py``). ``_reap_dead_node_queued`` is its queued-side,
executor-agnostic complement: a job pinned to a dead node *before any
claim* (``lease_until IS NULL``, still ``STATUS:queued``) is unclaimable
by every live worker (the claim path node-gates on
``meta.params.target_node``) yet matches neither sweep above — it
terminalizes the same way, tagged ``reaped:dead-node-queued``, leaving
quest loops (``idem_key`` ``quest_tick:*``) to ``quest/loop.py``'s own
cancel-plus-re-mint arm. ``_reap_off_lane_pinned`` (gr493226) covers the
live-host case both of those miss: the node still heartbeats but stopped
running the job's executor pass (the local-serving node went heartbeat-only and
its pinned seeds sat ~28h). Lane membership is read from ``worker_logs`` per-cycle
rows for ``job_<executor>`` on the pinned host — ran within 7 days, silent
past ``PRECIS_OFF_LANE_PIN_SILENCE_S`` (4h), and no live lease on that
worker process (a blocking dispatch silences its rotation). Queued and
expired-lease running jobs fail as infra, tagged ``reaped:off-lane-pin``
with ``meta.error`` naming the node, and raise one
``sweeper/off-lane-pin:<node>/<executor>`` alert that resolves when the
pass runs there again. A node that never ran the pass is left alone.

**Transition.** Per orphan: replace ``STATUS:running`` with
``STATUS:failed`` (``STATUS:cancelled`` for
:data:`_SWEEP_CANCEL_JOB_TYPES` — today ``quest_tick``, whose reconciler
treats ``cancelled`` as re-mint-now vs. ``failed``'s escalating backoff;
see :func:`_transition_to_failed`); tag ``OPEN:swept:claim-orphaned``;
call ``bubble_job_failure`` explicitly (the handler isn't in scope here;
skipped for the cancelled case — not a failure, the reconciler owns
recovery); append a ``job-swept`` event. This wakes the failure-bubble
cascade so the parent surfaces via nursery's child-failed detector.

**Container reap (best-effort, gr50905).** ``_kill_job_container`` fires
in the same transition, but the three lease-owning executors are already
excluded from it — dead code today except for a future non-lease-owning
per-job-container executor; see its docstring for the one still-live
path. ``_reap_stale_dft_containers`` is a separate watchdog that
force-removes any aged ``precis-job-*`` container regardless of DB-row
state — the actual recovery for a stuck ``struct_relax`` DFT container.
Per-pass when this host is the DFT node, ssh + throttled from everywhere
else (the DFT node may be heartbeat-only, gr310809).

**``unpark`` phase** (parked-leaf-recovery). Every live todo with an open
``child-failed:*`` tag is a candidate: ``meta.unpark_attempts`` /
``meta.last_parked_at`` drive an escalating cool-down (12h·2ᴺ —
12/24/48h). Below :data:`UNPARK_CAP` (3), once cooled down, every open
``child-failed:*``/``halt:orphan-retry-cap`` tag is stripped — the
parent re-enters the dispatch candidate set exactly as a manual unpark
would. At the cap, one ``child-failed-final`` tag latches and the leaf
is never touched again by this phase (human-only from there; see
``nursery._detect_child_failed_parked``'s aggregate finding). A bare
``tag(remove=['child-failed-final'])`` does NOT reset
``unpark_attempts`` — this phase advances it, and while the leaf still
carries an open ``child-failed:*`` tag it re-matches and re-latches
terminal on the next cycle; unparking a terminal leaf means removing
BOTH tags in one call, or using ``put(kind='job', mode='retry')``
(``handlers.job.JobHandler._retry_job``), which strips the latch AND
resets ``unpark_attempts`` so the leaf gets a fresh set of attempts. **Transient short-circuit** (retryable child-failed,
docs/backlog/todo-parked-transient-failures.md): when EVERY job named by
the leaf's live ``child-failed:<job_id>`` tags carries
``meta.retry_after`` (stamped by ``executors/_common.record_failure``'s
reason-text classifier — rate/spend limits, transient API faults), that
timestamp replaces the exponential cool-down: the leaf unparks as soon
as the latest ``retry_after`` passes. Attempts still bump and
:data:`UNPARK_CAP` still latches terminal, so a hard-down cause
escalates instead of retrying forever.

**Engine-changed re-arm** (gr498683). A ``child-failed-final`` latch is
terminal *for the engine that produced it*, not forever: a
deterministic latch records ``meta.parked_engine_version`` (the
autocatpath pin/rev the parking jobs were minted under — the same token
``quest.compute._autocatpath_engine_token`` folds into their idem
keys). Each pass compares it to the deployed token and, on a mismatch,
strips the latch + bubbles and resets the retry bookkeeping — an engine
fix like gr498003's releases its parked seeds with no manual tag-clear.
Leaves latched before the stamp existed carry nothing to compare and
stay human-only.

Pass shape: SQL-only, idempotent, ``system`` profile; per-row
``FOR UPDATE OF r SKIP LOCKED`` dedups racing sweepers; cheap enough to
run every cycle.

Run-backed queues use locked sweep helpers and refund reservations on close.
Retention removes ended runs and attachments, with a one-day floor so the
infrastructure breaker can still count every halt in its 30-minute window.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from mcp_dispatch_pg import read

from precis import jobapi, jobrun
from precis.alert_ids import RULES_BY_ID
from precis.alerts import (
    raise_alert,
    resolve_alert_by_fingerprint,
    resolve_quiet_alerts,
    resolve_stale_alerts,
)
from precis.jobrows import keys as jobrow_keys
from precis.jobrows import transition as jobrow_transition
from precis.jobrows.history import queue as jobrow_history
from precis.jobrows.live import queue as jobrow_live
from precis.store import Store
from precis.store.types import Tag
from precis.todo import TERMINAL_TODO_STATUSES
from precis.utils.job_bubble import bubble_job_failure, remove_child_failed_tags
from precis.workers import sweep_runs
from precis.workers.capability_probe import LOGIN_GATED_TOKENS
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
    lane_adapter_map,
    parent_pause_gaps,
    placement_gap,
    placement_requires,
    release_job_reservation,
    set_meta,
)
from precis.workers.host_liveness import silent_hosts
from precis.workers.nursery import (
    DEAD_WORKER_SILENCE_MIN,
    WORKER_CONTINUOUS_PROCESSES,
)
from precis.workers.runner import BatchResult

if TYPE_CHECKING:
    from psycopg import Connection

#: Cap the unschedulable scan so a huge queue can't make the per-minute
#: sweep expensive; a genuine capability outage trips the alert on the
#: first few jobs regardless.
_UNSCHEDULABLE_SCAN_CAP = 500

#: Executors that own the full lease-lifecycle for their own jobs
#: (boot epoch + epoch-aware
#: reclaim + generalized attempt cap) — :func:`_enumerate_orphans`
#: excludes their rows from the generic wall-clock sweep (see its
#: docstring). ``job_inproc`` is in the set (gr506045): it reclaims
#: stale running rows itself, so a swept→failed here would race — and
#: could win — its own reclaim, producing two owners for one row.
#: ``coordinator`` is deliberately absent: it doesn't opt
#: into ``reclaim_stale_running`` and has no reclaim path of its own, so
#: it still depends on this wall-clock sweep as its only crash recovery.
_LEASE_OWNING_EXECUTORS = frozenset(
    {"ssh_node", "claude_inproc", "claude_docker", "job_inproc"}
)

log = logging.getLogger(__name__)

#: Alert source for the unschedulable-job finding (``scheduler`` — the job
#: waits on a capability no host advertises, so it belongs to dispatch,
#: not to the sweeper that noticed it).
_SCHEDULER_ALERT_SOURCE = RULES_BY_ID["scheduler/unschedulable:{ref_id}"].rule

#: Alert source for the starved-control-job finding (``jobstarve`` — its
#: own source, NOT ``scheduler``/``sweeper``: ``resolve_stale_alerts``
#: resolves every open alert of a source outside the live set, so sharing
#: a source with another detector would make them auto-resolve each
#: other).
_STARVED_ALERT_SOURCE = RULES_BY_ID["jobstarve/control:{executor}"].rule

#: How long a control-class claimable job may wait before the starvation
#: alert fires (gr592211: release_poll sat 15+ min behind ~500s
#: ``derived_drain`` runs while every job_inproc slot held a drain).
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


#: Origins that rank at or above the recurring claim class (human 0,
#: agent 1, recurring 2 — ``executors/_common.py``'s ``_CLASS_RANK_CASE``).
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
            jobapi.Where(executor="job_inproc", states=CLAIMABLE),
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


STUCK_JOB_HOURS = _stuck_job_hours()

#: Bounded-retry knobs for the ``unpark`` phase (parked-leaf-recovery,
#: docs/backlog/parked-leaf-recovery.md) — mirrors ``_job_bubble``'s
#: ``ORPHAN_RETRY_CAP``/``ORPHAN_RETRY_WINDOW_HOURS`` shape. A parent may
#: be autonomously unparked this many times before the phase gives up and
#: latches ``child-failed-final`` instead — bounds wasted re-dispatch on a
#: leaf whose child keeps failing for a genuinely non-transient reason.
UNPARK_CAP = 3
#: Base cool-down (hours) before the FIRST (attempt 0) autonomous unpark;
#: doubles per subsequent attempt (12h, 24h, 48h for attempts 0/1/2).
_UNPARK_BASE_COOLDOWN_HOURS = 12
#: A todo already closed (by any means) is not an unpark candidate — the
#: shared terminal set, same one ``nursery._detect_child_failed_parked`` reads.
_UNPARK_TERMINAL_STATUSES = TERMINAL_TODO_STATUSES

#: The chunk-embedding model whose transient failures the sweeper re-opens.
_EMBED_MODEL = "bge-m3"

#: ``last_error`` fragments (SQL ILIKE) that mark an embed ``status='failed'``
#: row as a *transient backend outage* — the embedder was down / overloaded /
#: hit a memory spike — rather than a per-chunk fault. Such a row is safe to
#: re-open for a fresh attempt. The mid-2026 embedder wedge/crash-loop outages
#: stamped ~92k rows ``all embedder endpoints failed`` this way; the root cause
#: is since fixed (``EmbedderUnavailable`` now *defers* the batch instead of
#: stranding rows), so these are legacy debris that will never re-fail
#: transiently again. A stranded embedding also blocks that chunk's KeyBERT
#: keywords (they score against the vector), so re-opening cascades to
#: un-stick the downstream ``chunk_keywords`` backlog for free.
_EMBED_TRANSIENT_ERROR_PATTERNS = (
    "%all embedder endpoints failed%",
    "%out of memory%",
    "%timeout%",
    "%unavailable%",
    "%connection%",
)

#: The llm-v1 gloss summarizer whose transient failures the sweeper re-opens —
#: parallel to the embed case.
_SUMMARIZE_LLM_MODEL = "llm-v1"

#: ``last_error`` fragment marking an llm-v1 ``chunk_summaries`` failure as a
#: *transient backend blank*: the shared 80B returned "" under contention and it
#: was recorded as ``empty summary``. Root cause since fixed (llm_summarize
#: retries in-process + a looser cross-pass cap, 2cd78cc7); the ~5k rows
#: stranded before that landed are legacy debris safe to re-summarize.
_SUMMARIZE_TRANSIENT_ERROR_PATTERNS = ("%empty summary%",)

#: Only re-open a failed artifact row while its ``attempts`` stay under this — a
#: genuinely-poison chunk (real dim-mismatch / always-blank) must still
#: terminate rather than loop forever. Transient outages no longer re-strand
#: under current code, so this only backstops the rare genuine per-row fault.
_REOPEN_MAX_ATTEMPTS = 6


def _reopen_limit() -> int:
    """Per-pass cap on transient-failed artifact rows re-opened, per table
    (``PRECIS_EMBED_REOPEN_LIMIT``, default 1000, floor 0; 0 disables the whole
    re-open step). Bounded so each sweep stays cheap — the backlog drains over
    successive passes and the load-gated worker pass, not this re-open, is the
    real throughput throttle.
    """
    raw = os.environ.get("PRECIS_EMBED_REOPEN_LIMIT")
    if raw is None:
        return 1000
    try:
        return max(0, int(raw))
    except ValueError:
        return 1000


def _reopen_transient_failed_artifacts(
    store: Store,
    *,
    table: str,
    artifact_col: str,
    artifact: str,
    patterns: tuple[str, ...],
    limit: int,
) -> int:
    """Re-open a bounded batch of transient-classified ``status='failed'`` rows
    in a chunk-artifact table (``chunk_embeddings`` / ``chunk_summaries``) so the
    owning worker pass re-claims and re-derives them.

    Deletes the failed row (and any lingering ``chunk_claims`` lease): the claim
    treats a ``failed`` row as terminal ("done until a manual DELETE" —
    ``base.py`` / ``llm_summarize``), so removing it makes the chunk claimable
    again. ``table`` / ``artifact_col`` are internal constants (never user
    input), safe to interpolate; the rest is parameterized. Idempotent — once
    the backlog is drained the SELECT finds nothing; ``FOR UPDATE SKIP LOCKED``
    dedups racing sweepers across nodes. Returns the count re-opened.
    """
    if limit <= 0:
        return 0
    sql = f"""
        WITH doomed AS (
            SELECT chunk_id
              FROM {table}
             WHERE {artifact_col} = %(artifact)s
               AND status = 'failed'
               AND attempts < %(max_attempts)s
               AND last_error ILIKE ANY(%(patterns)s)
             ORDER BY chunk_id
             LIMIT %(limit)s
               FOR UPDATE SKIP LOCKED
        ),
        drop_claims AS (
            DELETE FROM chunk_claims cl
             USING doomed d
             WHERE cl.chunk_id = d.chunk_id AND cl.artifact = %(artifact)s
        )
        DELETE FROM {table} t
         USING doomed d
         WHERE t.chunk_id = d.chunk_id AND t.{artifact_col} = %(artifact)s
        RETURNING t.chunk_id
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            sql,
            {
                "artifact": artifact,
                "max_attempts": _REOPEN_MAX_ATTEMPTS,
                "patterns": list(patterns),
                "limit": limit,
            },
        ).fetchall()
        conn.commit()
        return len(rows)


def _reopen_transient_failed_embeds(store: Store, *, limit: int) -> int:
    """Embed re-open (see :func:`_reopen_transient_failed_artifacts`). This is
    the remediation ``EmbedHandler.write_ok`` prescribes. A stranded embedding
    also blocks that chunk's KeyBERT keywords, so re-opening cascades to
    un-stick the downstream ``chunk_keywords`` backlog for free."""
    return _reopen_transient_failed_artifacts(
        store,
        table="chunk_embeddings",
        artifact_col="embedder",
        artifact=_EMBED_MODEL,
        patterns=_EMBED_TRANSIENT_ERROR_PATTERNS,
        limit=limit,
    )


def _reopen_transient_failed_summaries(store: Store, *, limit: int) -> int:
    """llm-v1 gloss re-open (see :func:`_reopen_transient_failed_artifacts`).
    Recovers the ~5k ``chunk_summaries`` rows stranded ``empty summary`` before
    the llm_summarize in-process retry + looser cap (2cd78cc7) landed, so the
    now-retry-capable pass re-summarizes them."""
    return _reopen_transient_failed_artifacts(
        store,
        table="chunk_summaries",
        artifact_col="summarizer",
        artifact=_SUMMARIZE_LLM_MODEL,
        patterns=_SUMMARIZE_TRANSIENT_ERROR_PATTERNS,
        limit=limit,
    )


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


def _parking_run_ids(conn: Connection, parent: int) -> list[int | None]:
    ids: list[int | None] = []
    for tag in read.tags_of(conn, ids=[parent]):
        if tag.value.startswith("child-failed:"):
            value = tag.value.removeprefix("child-failed:")
            ids.append(
                int(value)
                if value.isascii() and value.isdigit() and int(value) < 2**63
                else None
            )
    return ids


def _retry_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def _transcript_retention_days() -> int:
    """Days to keep a job's full LLM ``meta.transcript`` before GC.

    Transcripts (the full stream-json of a plan_tick) are large; we keep
    a debugging window then drop them. ``PRECIS_TRANSCRIPT_RETENTION_DAYS``
    (default 30); the chunk-level job_summary/job_result stay regardless."""
    raw = os.environ.get("PRECIS_TRANSCRIPT_RETENTION_DAYS")
    if not raw:
        return 30
    try:
        return max(1, int(raw))
    except ValueError:
        return 30


def _gc_transcripts(store: Store) -> int:
    """Strip ``meta.transcript`` / ``meta.transcript_raw`` (job refs) and the
    prompt assembler input-capture pair ``meta.assembled_context`` /
    ``meta.assembled_context_at`` — the latter lands on a plan_tick's
    ``kind='job'`` ref or on the digest memory a structural/deep-review pass
    wrote (see :func:`precis.utils.prompt.persist_assembled_context`) — once
    older than the retention window.

    ``transcript_raw`` is the quest_tick coordinator's raw-LLM-output
    companion to ``transcript`` (gr170252, :func:`precis.quest.tick.
    _persist_job_transcript`) — same key family, same retention clock, no
    separate knob; stripped in the same UPDATE as ``transcript`` so a job
    never carries one without the other past the window.

    Two cheap UPDATEs on the same clock; returns the combined row count
    reaped."""
    days = _transcript_retention_days()
    with store.pool.connection() as conn:
        if jobapi.on_run():
            reaped = jobrun.sweep(
                conn,
                before=datetime.now(UTC) - max(timedelta(days=days), timedelta(days=1)),
                actor=jobapi.WORKER_ACTOR,
            )
            conn.commit()
            return reaped
        cur = jobrow_keys.drop_old_transcripts(conn, age=f"{days} days")
        reaped = cur or 0
        cur2 = jobrow_keys.drop_old_assembled_context(conn, age=f"{days} days")
        reaped += cur2 or 0
        conn.commit()
        return reaped


def _agentlog_retention_days() -> int:
    """Days to keep an agentlog (and its ``touched`` links) before GC.

    Run-attribution records accumulate one per tick; we keep a debugging
    window then reap them. ``PRECIS_AGENTLOG_RETENTION_DAYS`` (default
    falls back to :data:`precis.agentlog.RETENTION_DAYS`). The GC drops
    the ``touched`` links but never the chunks they point at."""
    from precis.agentlog import RETENTION_DAYS

    raw = os.environ.get("PRECIS_AGENTLOG_RETENTION_DAYS")
    if not raw:
        return RETENTION_DAYS
    try:
        return max(1, int(raw))
    except ValueError:
        return RETENTION_DAYS


def _route_log_retention_days() -> int:
    """Days to keep ``llm_call_log`` rows (+ orphaned blobs) before GC.

    ``PRECIS_LLM_LOG_RETENTION_DAYS`` (default
    :data:`precis.route_log.DEFAULT_RETENTION_DAYS`). Lite metadata rows are
    cheap, but a corpus-scale batch pass now writes one per chunk, so the log
    needs an actual pruner — this wires :func:`route_log.gc` into the sweep."""
    from precis import route_log

    raw = os.environ.get(route_log.RETENTION_DAYS_ENV)
    if not raw:
        return route_log.DEFAULT_RETENTION_DAYS
    try:
        return max(1, int(raw))
    except ValueError:
        return route_log.DEFAULT_RETENTION_DAYS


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


#: Rows to prune per sweep from ``worker_logs`` — bounded so the first drain of a
#: long-unpruned table stays a short DELETE; successive per-minute passes finish
#: the backlog, then it trickles at the aging rate.
_WORKER_LOG_GC_BATCH = 50_000
#: Fleet-wide single-flight key for the worker_logs pruner (ascii ``"wlgc"``).
#: The sweeper runs on every host, so an unguarded retention DELETE would pile up
#: — the exact failure ``route_log.gc`` had. Xact-scoped, auto-released at commit.
_WORKER_LOG_GC_LOCK = 0x776C6763
#: One bounded retention batch; params ``(interval text, limit)``. The
#: subquery's bare ``ts`` range is served by ``worker_logs_ts_idx`` (0315).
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


#: Fleet-wide single-flight key for the kind_provider pruner (ascii ``"kpgc"``).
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


#: Fleet-wide single-flight key for the vault.events pruner (ascii ``"vegc"``).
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


#: app_state marker + refresh window for the heading-intent prune piggy-back
#: (source-backfill slice 8b.4). Throttled to once per this window; between runs
#: the sweeper does one cheap ``app_state`` read.
_INTENT_PRUNE_STATE_KEY = "heading_intent_prune:last_run"


def _intent_prune_refresh_hours() -> float:
    raw = os.environ.get("PRECIS_HEADING_INTENT_PRUNE_HOURS")
    try:
        return max(0.1, float(raw)) if raw else 6.0
    except ValueError:
        return 6.0


def _prune_dangling_intents(store: Store) -> int:
    """Throttled piggy-back: retire heading-intent notes whose anchored heading no
    longer resolves (the rename/delete orphan case — a heading edit is DELETE+INSERT,
    so its ``dc<id>`` anchor goes dead). The deterministic hygiene heal for slice 8b,
    same shape as ``paper_hygiene`` repointing links off soft-deleted refs.

    Gated to once per ``PRECIS_HEADING_INTENT_PRUNE_HOURS`` (default 6) via an
    ``app_state`` marker so the per-minute, cluster-wide sweep doesn't rescan every
    intent each cycle. The shared marker plus the idempotent soft-delete serialise it
    across nodes without a lock — a rare double-run just reaps the same orphans
    twice, harmlessly. Returns the number retired (0 when throttled)."""
    last = store.get_setting(_INTENT_PRUNE_STATE_KEY)
    if last:
        try:
            if datetime.now(UTC) - datetime.fromisoformat(last) < timedelta(
                hours=_intent_prune_refresh_hours()
            ):
                return 0
        except ValueError:
            pass  # unparseable marker → treat as due
    from precis.backfill.heading_intent import prune_dangling

    retired = prune_dangling(store)
    store.set_setting(_INTENT_PRUNE_STATE_KEY, datetime.now(UTC).isoformat())
    return len(retired)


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
        lane_map = lane_adapter_map(conn)
        advertised = set().union(*by_host.values()) if by_host else set()
        rows = jobapi.runs(
            conn,
            jobapi.Where(states=CLAIMABLE),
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
        gap = placement_gap(meta, by_host, lane_map)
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
    """Detect orphans, lock-and-transition each, return BatchResult.

    Also GCs stale LLM transcripts + assembled-context captures
    (``meta.transcript`` / ``meta.assembled_context`` older than the
    retention window) and stale agentlogs (run-attribution records +
    their ``touched`` links, never the chunks) — cheap piggy-backs on
    the per-minute sweep.

    Counters:

    * ``claimed`` = candidate orphans the SELECT surfaced
    * ``ok`` = orphans actually transitioned to ``STATUS:failed``
    * ``failed`` = orphans skipped due to a lost race (another worker
      held the row, or its status changed between enumeration and lock)
    """
    reaped = _gc_transcripts(store)
    if reaped:
        log.info(
            "sweeper: GC'd %d stale job transcript / assembled-context row(s)",
            reaped,
        )
    from precis import agentlog

    reaped_logs = agentlog.gc_stale_logs(
        store, older_than_days=_agentlog_retention_days()
    )
    if reaped_logs:
        log.info("sweeper: GC'd %d stale agentlog(s)", reaped_logs)
    from precis import fleet

    reaped_fleet = fleet.gc_dead_rows(store)
    if reaped_fleet:
        log.info("sweeper: retired %d dead fleet row(s)", reaped_fleet)
    from precis import route_log

    # Rollup before GC (gr575088): aggregates land ahead of the retention
    # horizon so history survives as buckets after raw rows prune.
    rolled = route_log.rollup(store, retention_days=_route_log_retention_days())
    if rolled:
        log.info("sweeper: rolled up %d llm_call_log hour(s)", rolled)
    reaped_calls = route_log.gc(store, retention_days=_route_log_retention_days())
    if reaped_calls:
        log.info("sweeper: GC'd %d stale llm_call_log row(s)", reaped_calls)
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
    reopen_limit = _reopen_limit()
    reopened = _reopen_transient_failed_embeds(store, limit=reopen_limit)
    if reopened:
        log.info(
            "sweeper: re-opened %d transient-failed embed row(s) for re-embedding "
            "(also un-blocks their chunk_keywords)",
            reopened,
        )
    reopened_sum = _reopen_transient_failed_summaries(store, limit=reopen_limit)
    if reopened_sum:
        log.info(
            "sweeper: re-opened %d transient-failed llm-v1 summary row(s) "
            "for re-summarization",
            reopened_sum,
        )
    pruned_intents = _prune_dangling_intents(store)
    if pruned_intents:
        log.info(
            "sweeper: retired %d dangling heading-intent note(s) (anchor heading gone)",
            pruned_intents,
        )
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
    reaped_dft = _reap_stale_dft_containers()
    if reaped_dft:
        log.warning(
            "sweeper: reaped %d stale DFT compute container(s) past the "
            "safety threshold (gripe 50905)",
            reaped_dft,
        )
    # Claim-registry epoch arm (self-healing-spine Layer 1 slice 1) — one
    # declarative pass over every claim type carrying boot-epoch identity
    # (slot holds, agentlogs); reclaims the moment a holder's generation is
    # provably replaced instead of waiting out a TTL (or, for agentlogs,
    # forever). Job leases keep their in-claim machinery (`executors/
    # _common.py`) — see `workers/reaper.py`.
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
    # ``unpark`` phase (parked-leaf-recovery) — a DISTINCT pass over
    # ``child-failed:*``-latched todos, unconditional and fleet-wide like
    # the dead-node reap above; called before the generic orphan sweep's
    # early return (below) so an otherwise-empty pass still drains it.
    unparked = _run_unpark_pass(store, limit=limit)
    if unparked:
        log.warning(
            "sweeper: autonomously unparked %d child-failed leaf/leaves "
            "(bounded retry, cool-down elapsed)",
            unparked,
        )
    threshold_hours = _stuck_job_hours()
    candidates = _enumerate_orphans(store, threshold_hours, limit=limit)
    if not candidates:
        return BatchResult(handler="sweeper", claimed=0, ok=0, failed=0)
    n_ok = 0
    n_failed = 0
    for orphan in candidates:
        if _transition_to_failed(store, orphan, threshold_hours):
            if jobapi.on_run():
                if orphan.meta.get("job_type") not in _SWEEP_CANCEL_JOB_TYPES:
                    bubble_job_failure(store, orphan.ref_id)
                _kill_job_container(orphan.ref_id, orphan.meta)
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
    """Find ``kind='job'`` refs whose current STATUS:running tag is stale.

    "Current STATUS" is the most-recently-applied ``STATUS:`` tag (the
    handler writes with ``replace_prefix=True``, so only one
    ``STATUS:`` row per ref ever exists at a given time). Its
    ``ref_tags.created_at`` is the claim timestamp.

    **Lease-owning executors are excluded (§H piece 6).** ``ssh_node``,
    ``claude_inproc``, ``claude_docker`` and ``job_inproc`` all reclaim
    their own
    expired-lease running jobs (epoch-aware lease-steal + generalized
    attempt cap, ``executors/_common.py``'s ``claim_executor_jobs`` /
    ``poison_guard``), so a swept→failed here would race — and could win —
    the steal, stranding the barrier instead of retrying it. Each of those
    executors owns the full crash-recovery story for its jobs now (a
    same-node successor reclaims in one pass via the epoch arm; a hang is
    still caught by the expiry arm and capped by ``meta.attempts``) — the
    sweeper must not fail them out from under it — *unless* there is no
    live executor left to race at all, which is the one case
    :func:`_enumerate_dead_node_orphans` / :func:`_reap_dead_node_orphans`
    reap instead (gr172886 part-b, ``ssh_node``-only, a distinct pass —
    this exclusion itself is unchanged). ``coordinator`` (and any future
    executor that doesn't opt into ``reclaim_stale_running``) is
    deliberately NOT in this exclusion list — it still relies on this
    wall-clock sweep as its only crash recovery (see
    ``executors/coordinator.py``'s own note on the gap), so excluding
    "every row with a lease" rather than "every row from a lease-owning
    executor" would silently strand a crashed coordinator slice forever.
    """
    with store.pool.connection() as conn:
        now = datetime.now(UTC)
        rows = jobapi.runs(
            conn,
            jobapi.Where(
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


#: Grace past ``lease_until`` before a dead-node orphan is reap-eligible
#: (seconds). Small and dedicated (unlike :data:`STUCK_JOB_HOURS`) because
#: the predicate that actually gates the reap is target-node deadness, not
#: this margin — it only absorbs clock skew / a lease stamped moments ago.
#: ``PRECIS_DEAD_NODE_REAP_GRACE_S``, default 300 (5 min).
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
    """Find ``STATUS:running`` ``ssh_node`` jobs whose target node is dead.

    Distinct from :func:`_enumerate_orphans` (which excludes ``ssh_node``
    entirely). A candidate here must satisfy ALL of:

    1. ``meta.executor = 'ssh_node'`` and currently ``STATUS:running``;
    2. ``meta.lease_until`` non-null and expired by more than ``grace_s``
       — the same lease-expired predicate :func:`_enumerate_orphans` /
       :func:`claim_executor_jobs` use, plus a small margin;
    3. ``meta.params.target_node`` is set (a null target can never be
       proven dead, so such a job is left alone — see the NULL join below),
       AND that host is *provably dead*: no ``worker_logs`` row for either
       continuous daemon (:data:`WORKER_CONTINUOUS_PROCESSES`) within
       :data:`DEAD_WORKER_SILENCE_MIN`, AND no fresh ``host_heartbeat`` row
       (mirrors ``nursery.py``'s ``_detect_dead_workers`` host-alive check,
       3-minute freshness) — i.e. the *host itself* looks down, not just one
       wedged process, which is what makes an external terminalize safe:
       there is no live executor left on that node to race via
       ``reclaim_stale_running``.
    """
    if jobapi.on_run():
        now = datetime.now(UTC)
        with store.pool.connection() as conn:
            runs = jobapi.runs(
                conn,
                jobapi.Where(states=["running"], executor="ssh_node", lease="dead"),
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
    with store.pool.connection() as conn:
        rows = jobrow_live.dead_node_orphans(
            conn,
            grace=f"{grace_s} seconds",
            processes=list(WORKER_CONTINUOUS_PROCESSES),
            silence=f"{DEAD_WORKER_SILENCE_MIN} minutes",
            limit=limit,
        )
    return [
        _DeadNodeOrphan(ref_id=int(r[0]), target_node=str(r[1]), meta=dict(r[2] or {}))
        for r in rows
    ]


def _transition_dead_node_orphan_to_failed(
    store: Store, orphan: _DeadNodeOrphan, grace_s: int
) -> bool:
    """Lock the job, re-verify the dead-node predicate, terminalize to failed.

    Mirrors the ``ssh_node`` executor's own poison-guard terminal transition
    (``executors/ssh_node.py``'s ``_MAX_ATTEMPTS`` crash-loop guard)
    **exactly**: ``STATUS`` → ``failed``, ``meta.failure_class = 'infra'``,
    then :func:`bubble_job_failure` — so this reads as an infra death to
    every downstream consumer (the quest harvest's ``failure_class``-gated
    retry-vs-rule-out branch), never a physical rule-out.
    Tagged ``reaped:dead-node-orphan`` — distinct from
    :func:`_transition_to_failed`'s ``swept:claim-orphaned`` and
    ``quest/loop.py``'s ``reaped:reboot-orphan`` — so the three recovery
    paths stay legible in the tag history.

    Returns ``True`` on successful transition, ``False`` on a lost race
    (someone else already transitioned the row, or the dead-node predicate
    no longer holds by the time this locks it — e.g. the node came back).
    """
    with store.tx() as conn:
        if jobapi.on_run():
            if orphan.target_node not in silent_hosts(store, [orphan.target_node]):
                return False
            now = datetime.now(UTC)
            reason = f"sweeper: failed dead-node orphan — target_node={orphan.target_node} provably dead (lease expired past the {grace_s}s grace and the node has no live worker or heartbeat)"
            changed = sweep_runs.close_runs(
                conn,
                jobapi.Where(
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
        row = jobrow_transition.fail_orphan_on_dead_node(
            conn,
            job_id=orphan.ref_id,
            grace=f"{grace_s} seconds",
            host=orphan.target_node,
            processes=list(WORKER_CONTINUOUS_PROCESSES),
            silence=f"{DEAD_WORKER_SILENCE_MIN} minutes",
        )
        if row is None:
            return False
        store.add_tag(
            orphan.ref_id,
            Tag.closed("STATUS", "failed"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        # INFRA, not a physical verdict — the worker/node died, the compute
        # never rendered a real answer (mirrors ssh_node.py's own poison-guard
        # ``_set_meta(conn, ref_id, failure_class="infra")``).
        set_meta(conn, orphan.ref_id, failure_class="infra")
        store.add_tag(
            orphan.ref_id,
            Tag.open("reaped:dead-node-orphan"),
            set_by="system",
            conn=conn,
        )
        reason = (
            f"sweeper: failed dead-node orphan — target_node="
            f"{orphan.target_node} provably dead (lease expired past the "
            f"{grace_s}s grace and the node has no live worker or heartbeat)"
        )
        set_meta(conn, orphan.ref_id, error=reason)
        append_chunk(store, orphan.ref_id, JOB_EVENT_KIND, reason, conn=conn)
        store.append_event(
            orphan.ref_id,
            source="sweeper",
            event="compute-reaped",
            payload={"target_node": orphan.target_node, "cause": "dead-node-orphan"},
            conn=conn,
        )
        # Refund the crashed job's resource reservation (mirrors
        # ``_transition_to_failed`` — idempotent no-op if nothing reserved).
        release_job_reservation(conn, orphan.ref_id)
    # Bubble + container-kill run outside the tx, same as
    # ``_transition_to_failed`` — see its comment for why.
    bubble_job_failure(store, orphan.ref_id)
    _kill_job_container(orphan.ref_id, orphan.meta)
    return True


def _reap_dead_node_orphans(store: Store, *, limit: int) -> int:
    """Run the dead-node compute-lane reap pass (gr172886 part-b).

    Per-job wrapped so one job's failure (a raised exception mid-transition)
    can never abort the rest of the sweep — the same defensive shape as
    :func:`_kill_job_container` / :func:`_reap_stale_dft_containers`, just
    applied per-candidate here since this reap does real DB writes (those
    two are already fully self-contained try/except). Returns the count
    actually reaped.
    """
    grace_s = _dead_node_reap_grace_s()
    candidates = _enumerate_dead_node_orphans(store, grace_s, limit=limit)
    n = 0
    for orphan in candidates:
        try:
            if _transition_dead_node_orphan_to_failed(store, orphan, grace_s):
                if jobapi.on_run():
                    bubble_job_failure(store, orphan.ref_id)
                    _kill_job_container(orphan.ref_id, orphan.meta)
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


#: Minimum age of a queued pinned job before the dead-node queued reap will
#: touch it (seconds). Larger than :func:`_dead_node_reap_grace_s`'s
#: post-lease margin because there is no lease here to anchor on — only
#: ``refs.created_at`` — and a job minted moments before a node reboot must
#: not be raced (mirrors ``quest/loop.py``'s
#: ``PRECIS_QUEST_LOOP_ORPHAN_GRACE_S`` choice for the same predicate).
#: ``PRECIS_DEAD_NODE_QUEUED_GRACE_S``, default 600 (10 min).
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
    """Find ``STATUS:queued``, never-claimed jobs pinned to a dead node.

    The executor-agnostic complement to :func:`_enumerate_dead_node_orphans`
    (gr292747 follow-through): every executor's claim path node-gates on
    ``meta.params.target_node`` (``executors/_common.py``'s
    ``claim_executor_jobs``, ``ssh_node.py`` / ``claude_docker.py``'s own
    claim SQL, the coordinator's pin check), so a queued job pinned to a
    node that died before any claim is unclaimable by every live worker —
    and, with ``lease_until IS NULL``, invisible to both the generic
    timeout sweep (``STATUS:running`` only) and the running-side dead-node
    reap (non-null expired lease required). Its ``idem_key`` then blocks any
    re-mint forever. That executor doesn't matter here is also what makes
    the reap safe: no claim ever happened, so there is no executor-owned
    recovery to race.

    A candidate must satisfy ALL of:

    1. currently ``STATUS:queued`` (any executor);
    2. ``meta.lease_until IS NULL`` — never claimed; a claimed-then-died
       job belongs to the running-side arms;
    3. ``meta.params.target_node`` is set — an unpinned job is claimable
       by any live worker and can never wedge this way;
    4. NOT a quest loop (``idem_key`` prefix ``quest_tick:``) —
       ``quest/loop.py``'s ``_reap_dead_node_pinned_loop`` owns those with
       cancel-plus-re-mint semantics this pass can't replicate;
    5. ``refs.created_at`` older than ``grace_s`` — a pinned job minted
       during a reboot window is left alone rather than raced;
    6. the target node is *provably dead* — the same worker_logs-silence +
       no-fresh-``host_heartbeat`` predicate as
       :func:`_enumerate_dead_node_orphans`.
    """
    if jobapi.on_run():
        with store.pool.connection() as conn:
            runs = jobapi.runs(
                conn,
                jobapi.Where(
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
            if run.target_host in hosts
            and run.lease_until is None
            and not (run.idem_key or "").startswith("quest_tick:")
        ][:limit]
    with store.pool.connection() as conn:
        rows = jobrow_live.dead_node_queued(
            conn,
            grace=f"{grace_s} seconds",
            processes=list(WORKER_CONTINUOUS_PROCESSES),
            silence=f"{DEAD_WORKER_SILENCE_MIN} minutes",
            limit=limit,
            claimable_statuses=list(CLAIMABLE),
        )
    return [
        _DeadNodeOrphan(ref_id=int(r[0]), target_node=str(r[1]), meta=dict(r[2] or {}))
        for r in rows
    ]


def _transition_dead_node_queued_to_failed(
    store: Store, orphan: _DeadNodeOrphan, grace_s: int
) -> bool:
    """Lock the queued job, re-verify the predicate, terminalize to failed.

    Same terminal shape as :func:`_transition_dead_node_orphan_to_failed`
    (``STATUS:failed`` + ``meta.failure_class='infra'`` +
    :func:`bubble_job_failure`) so downstream consumers — the bubble's
    bounded infra retry, the quest harvest's retry-vs-rule-out branch —
    read it as an infra death, never a physical verdict. Tagged
    ``reaped:dead-node-queued``, distinct from the running-side
    ``reaped:dead-node-orphan`` and the loop arm's ``reaped:dead-node-pin``
    so the recovery paths stay legible. A bounded re-mint from the bubble
    re-derives ``target_node`` at mint time (env/topology), so retries are
    not doomed to the same dead pin.

    No reservation refund and no container kill: the job was never claimed,
    so nothing was ever reserved or started.

    Returns ``True`` on successful transition, ``False`` on a lost race
    (claimed, transitioned, or the node came back by the time this locks).
    """
    with store.tx() as conn:
        if jobapi.on_run():
            if orphan.target_node not in silent_hosts(store, [orphan.target_node]):
                return False
            reason = f"sweeper: failed dead-node queued job — pinned target_node={orphan.target_node} provably dead before any claim (queued {grace_s}s+ past grace with no live worker or heartbeat); the compute never ran"
            changed = sweep_runs.close_runs(
                conn,
                jobapi.Where(
                    ids=[orphan.ref_id],
                    states=CLAIMABLE,
                    target_host=orphan.target_node,
                    time="created_at",
                    until=datetime.now(UTC) - timedelta(seconds=grace_s),
                ),
                "failed",
                error=reason,
                limit=1,
                keep=lambda run: (
                    run.lease_until is not None
                    or (run.idem_key or "").startswith("quest_tick:")
                ),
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
        row = jobrow_transition.fail_queued_on_dead_node(
            conn,
            job_id=orphan.ref_id,
            grace=f"{grace_s} seconds",
            host=orphan.target_node,
            processes=list(WORKER_CONTINUOUS_PROCESSES),
            silence=f"{DEAD_WORKER_SILENCE_MIN} minutes",
            claimable_statuses=list(CLAIMABLE),
        )
        if row is None:
            return False
        store.add_tag(
            orphan.ref_id,
            Tag.closed("STATUS", "failed"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        # INFRA — the pinned-to node died before any claim; the compute
        # never ran at all, so this says nothing about the content.
        set_meta(conn, orphan.ref_id, failure_class="infra")
        store.add_tag(
            orphan.ref_id,
            Tag.open("reaped:dead-node-queued"),
            set_by="system",
            conn=conn,
        )
        # The reason goes where a reader of the job record looks —
        # ``meta.error`` plus a ``job_event`` chunk (gr522898: without it
        # the harvested failure detail was a bare ``failure_class``).
        reason = (
            f"sweeper: failed dead-node queued job — pinned target_node="
            f"{orphan.target_node} provably dead before any claim "
            f"(queued {grace_s}s+ past grace with no live worker or "
            "heartbeat); the compute never ran"
        )
        set_meta(conn, orphan.ref_id, error=reason)
        append_chunk(store, orphan.ref_id, JOB_EVENT_KIND, reason, conn=conn)
        store.append_event(
            orphan.ref_id,
            source="sweeper",
            event="job-reaped",
            payload={"target_node": orphan.target_node, "cause": "dead-node-queued"},
            conn=conn,
        )
    # Bubble outside the tx, same as _transition_dead_node_orphan_to_failed.
    bubble_job_failure(store, orphan.ref_id)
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
                if jobapi.on_run():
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


# ── off-lane pinned reap (gr493226) ───────────────────────────────────

_OFF_LANE_ALERT_SOURCE = RULES_BY_ID["sweeper/off-lane-pin:{host}/{executor}"].rule
_OFF_LANE_FP_PREFIX = "off-lane-pin:"
_OFF_LANE_TAG = "reaped:off-lane-pin"
#: How far back a node must have run the pass to count as having *left* the
#: lane — the same 7-day history ``conditions._probe_pass_dead`` learns from.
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
    """job_type → its declared queued TTL in seconds
    (``JobTypeSpec.queue_ttl_s``) — the types whose queued rows
    :func:`_reap_overqueued` may cancel. Stateless live-scan types
    (``JobTypeSpec.queue_ttl_exempt``, gr508975) never appear."""
    from precis.workers.job_types import get_job_type, known_job_types

    out: dict[str, int] = {}
    for name in known_job_types():
        spec = get_job_type(name)
        if spec is None or spec.queue_ttl_exempt or not spec.queue_ttl_s:
            continue
        out[name] = int(spec.queue_ttl_s)
    return out


def _reap_overqueued(store: Store, *, limit: int) -> int:
    """Cancel queued jobs sitting past their job_type's queue TTL
    (gr506771).

    A queued run whose input has rotted — re-scanning state from hours
    ago (a garden job once sat 9.4h) — is worse than a skipped tick:
    ``dedupe_pending`` already keeps new ticks from piling on, but the
    stale queued job itself would still execute whenever its host came
    back. Types opt in via ``JobTypeSpec.queue_ttl_s``; past it the job
    ends ``STATUS:cancelled`` (not failed — no bubble, no retry count)
    with the reason on the row and in a ``job_event`` chunk. Stateless
    live-scan types declare ``JobTypeSpec.queue_ttl_exempt`` instead
    (Reto ruling 2026-10-23, gr508975 option (a) — graph_garden first):
    they read live graph state at claim time, so a long wait leaves no
    stale input. Queued age is read off the STATUS:queued tag's
    ``created_at``, so a re-queued job's clock restarts exactly when it
    re-entered the queue. No reservation refund needed: a queued job
    was never claimed.
    """
    ttls = _queue_ttl_job_types()
    if not ttls:
        return 0
    if jobapi.on_run():
        n = 0
        now = datetime.now(UTC)
        with store.tx() as conn:
            for job_type, ttl in sorted(ttls.items()):
                reason = (
                    f"sweeper: failed queued run — past job_type queue_ttl_s {ttl}s"
                )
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
    oldest = min(ttls.values())
    with store.pool.connection() as conn:
        rows = jobrow_transition.reap_overqueued(
            conn,
            claimable_statuses=list(CLAIMABLE),
            job_types=sorted(ttls),
            oldest_seconds=oldest,
            limit=limit,
        )
        n = 0
        for ref_id, jt in rows:
            ttl = ttls[str(jt)]
            # Rows older than the *smallest* TTL were fetched; re-check
            # this row's own bound inside the lock.
            row = jobapi.get(conn, int(ref_id))
            if row is None or row.state not in CLAIMABLE:
                continue
            age = (datetime.now(UTC) - row.queued_at).total_seconds()
            if age < ttl:
                continue
            reason = (
                f"sweeper: cancelled queued run — STATUS:queued for "
                f"{age / 3600:.1f}h, past job_type queue_ttl_s "
                f"{ttl}s (gr506771)"
            )
            store.add_tag(
                int(ref_id),
                Tag.closed("STATUS", "cancelled"),
                set_by="system",
                replace_prefix=True,
                conn=conn,
            )
            set_meta(conn, int(ref_id), error=reason)
            append_chunk(store, int(ref_id), JOB_EVENT_KIND, reason, conn=conn)
            store.append_event(
                int(ref_id),
                source="sweeper",
                event="job-reaped",
                payload={"cause": "overqueued", "queue_ttl_s": ttl},
                conn=conn,
            )
            log.info("sweeper: job #%d cancelled (overqueued, jt=%s)", ref_id, jt)
            n += 1
        conn.commit()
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
            states=("running",), holder_host=node, holder_process=seen.process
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


#: A pinned job the off-lane arm may examine: queued past the queued grace
#: (claimed before or not — nothing holds a queued job), or a lease-owning
#: executor's running job whose lease expired past the running grace (the
#: generic sweep owns the rest). Quest loops stay with ``quest/loop.py``.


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
    """Lock the job, re-verify status, pin and lane, terminalize to failed.

    Same terminal shape as the dead-node reaps (``STATUS:failed`` +
    ``meta.failure_class='infra'`` + :func:`bubble_job_failure`), plus
    ``meta.error`` and a ``job_event`` chunk naming the node and the silent
    pass, so the job reads why it died. Tagged ``reaped:off-lane-pin``.
    Returns the pass's last sighting on success, ``None`` on a lost race
    (claimed, transitioned, or the node rejoined the lane).
    """
    with store.tx() as conn:
        if jobapi.on_run():
            since = _off_lane_since(conn, job.target_node, job.executor, silence_s)
            if since is None:
                return None
            now = datetime.now(UTC)
            reason = _off_lane_reason(job, since, silence_s)

            def keep(run: jobapi.Run) -> bool:
                return (run.idem_key or "").startswith("quest_tick:") or not (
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
        row = jobrow_transition.fail_off_lane(
            conn,
            job_id=job.ref_id,
            status=job.status,
            host=job.target_node,
            executor=job.executor,
            running_grace_seconds=running_grace_s,
            claimable_statuses=list(CLAIMABLE),
        )
        if row is None:
            return None
        since = _off_lane_since(conn, job.target_node, job.executor, silence_s)
        if since is None:
            return None
        reason = _off_lane_reason(job, since, silence_s)
        store.add_tag(
            job.ref_id,
            Tag.closed("STATUS", "failed"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        set_meta(conn, job.ref_id, failure_class="infra", error=reason)
        store.add_tag(job.ref_id, Tag.open(_OFF_LANE_TAG), set_by="system", conn=conn)
        append_chunk(store, job.ref_id, JOB_EVENT_KIND, reason, conn=conn)
        store.append_event(
            job.ref_id,
            source="sweeper",
            event="job-reaped",
            payload={
                "target_node": job.target_node,
                "executor": job.executor,
                "cause": "off-lane-pin",
                "pass_last_seen": since.isoformat(),
            },
            conn=conn,
        )
        release_job_reservation(conn, job.ref_id)
    bubble_job_failure(store, job.ref_id)
    if job.status == "running":
        _kill_job_container(job.ref_id, job.meta)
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
        rows = conn.execute(
            "SELECT fingerprint FROM refs WHERE kind = 'alert' "
            "AND retired_at IS NULL AND resolved_at IS NULL "
            "AND alert_source = %s AND fingerprint LIKE %s",
            (_OFF_LANE_ALERT_SOURCE, f"{_OFF_LANE_FP_PREFIX}%"),
        ).fetchall()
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
    """Fail pinned jobs whose node has left their executor's lane (gr493226).

    The dead-node reaps call a node dead only when the *host* is down. A
    host that still heartbeats but no longer runs the job's executor pass
    (the local-serving node went heartbeat-only and its pinned ``autocatpath_seed`` jobs
    sat ~28h) is invisible to them, and every claim path node-gates on the
    pin, so nothing else can take the job. Here a node has left the lane
    when it ran ``job_<executor>`` within the last week, has not for
    :func:`_off_lane_silence_s`, and no job leased to that worker process
    holds a live lease (:func:`_off_lane_since`). A node with no history is
    left alone: it never proved it was in the lane.

    Lane state is probed once per ``(node, executor)`` pair before any job
    is listed, so ``limit`` only ever counts jobs on off-lane nodes (a
    deep queue pinned to a healthy node can't hide one). One alert per
    pair; it resolves when the pass runs on the node again. Per-job
    wrapped like :func:`_reap_dead_node_orphans`. Returns the count reaped.
    """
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
                states=CLAIMABLE,
                time="created_at",
                until=now - timedelta(seconds=queued_grace_s),
            ),
            by=by,
        )
        running = jobapi.count(conn, jobapi.Where(states=("running",)), by=by)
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
                    target_host=node,
                    executor=executor,
                    states=(*CLAIMABLE, "running"),
                ),
                order="oldest",
            )
            rows.extend(
                run
                for run in candidates
                if not (run.idem_key or "").startswith("quest_tick:")
                and (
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
        if jobapi.on_run():
            bubble_job_failure(store, job.ref_id)
            if job.status == "running":
                _kill_job_container(job.ref_id, job.meta)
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


def _kill_job_container(ref_id: int, meta: dict) -> None:
    """Best-effort, immediate reap of a compute-lane job's container the
    moment the sweeper fails its DB row (gripe 50905) — instead of leaving a
    live container (and, for a DFT relax, the GPU it holds) to a lazy
    per-boot reconcile. Matches only a known container-naming convention
    keyed off ``meta`` (never a blanket kill); a docker/ssh failure is
    logged and swallowed so it can never abort the sweep.

    Only the ``struct_relax``/``electronic_analysis``
    (``ssh_node``-executor) branch is live today:
    it's reached from :func:`_transition_dead_node_orphan_to_failed`
    (gr172886 part-b's dead-node reap, the one case ``ssh_node`` rows DO
    still terminalize outside their own executor). A ``claude_docker``
    branch used to fire from the generic timeout sweep too, but §H piece 6
    excluded that executor from :func:`_enumerate_orphans` (it now reaps
    its own container on every terminal path, including a wall-clock
    deadline kill — see ``executors/claude_docker.py``'s ``_poll_job`` /
    ``_terminate``), so that branch would never be called and was removed
    rather than left as unreachable dead code.
    """
    try:
        job_type = meta.get("job_type")
        if job_type in ("struct_relax", "electronic_analysis"):
            from precis.workers.job_types import struct_relax

            params = meta.get("params") or {}
            target_node = params.get("target_node")
            # The container name is ``precis-job-<structure_ref_id>`` —
            # the STRUCTURE ref, not this job's (both job types stage by
            # structure so a relax and an analysis on one design share the
            # mutex). Passing the job id would name a container that
            # doesn't exist and leave the real one orphaned.
            try:
                container_ref = int(params.get("structure_ref_id") or ref_id)
            except (TypeError, ValueError):
                container_ref = ref_id
            # kill_container now verifies removal (gripe 310809) instead of
            # reporting success on a bare "command issued" — log the honest
            # outcome rather than assuming the old always-True.
            if not struct_relax.kill_container(container_ref, node=target_node):
                log.warning(
                    "sweeper: container kill for job #%d on %s was not verified "
                    "removed — it may still be occupying the node/GPU",
                    ref_id,
                    target_node,
                )
    except Exception:  # pragma: no cover - defensive
        log.warning("sweeper: container kill for job #%d raised", ref_id, exc_info=True)


#: Minimum seconds between *remote* stale-DFT-container reaps from this
#: process (``PRECIS_DFT_REMOTE_REAP_INTERVAL_S``). The DFT node may run a
#: heartbeat-only worker (the second DGX node does), so no sweeper pass ever executes
#: there — sweeper hosts must reap it over ssh (gr310809), but the
#: per-minute pass must not fan an ssh + ``docker ps`` at the node from
#: every host every pass, so the remote leg is throttled per process.
_REMOTE_DFT_REAP_INTERVAL_S_DEFAULT = 1800.0

_last_remote_dft_reap: float = float("-inf")


def _remote_dft_reap_interval_s() -> float:
    raw = os.environ.get("PRECIS_DFT_REMOTE_REAP_INTERVAL_S")
    try:
        return max(60.0, float(raw)) if raw else _REMOTE_DFT_REAP_INTERVAL_S_DEFAULT
    except ValueError:
        return _REMOTE_DFT_REAP_INTERVAL_S_DEFAULT


def _reap_stale_dft_containers() -> int:
    """Belt-and-suspenders for gripe 50905: force-remove any
    ``precis-job-*`` container on the DFT node past the stale-age
    threshold, independent of its owning job's DB row (covers a container
    whose row was already swept/deleted, or any other way a container
    outlives its row — e.g. the ``ssh_node`` executor is excluded from the
    generic timeout sweep above, so ``_kill_job_container`` never fires for
    it). Runs locally every pass when this host *is* the DFT node;
    otherwise reaps over ssh, throttled by
    :func:`_remote_dft_reap_interval_s` — the DFT node may run a
    heartbeat-only worker with no sweeper of its own (gr310809: two wedged
    containers survived 6 days because the local-only gate made this
    watchdog dead code fleet-wide). Best-effort, never raises — including
    the import itself, so a broken/missing job_type module can never abort
    the rest of the sweeper pass (timeout sweep, embed re-open, log GC, …)."""
    try:
        from precis.workers.job_types import struct_relax

        if struct_relax._NODE is None:
            return 0
        if os.environ.get("PRECIS_NODE") != struct_relax._NODE:
            global _last_remote_dft_reap
            now = time.monotonic()
            if now - _last_remote_dft_reap < _remote_dft_reap_interval_s():
                return 0
            # Stamp before the attempt so a failing ssh path is retried at
            # the throttle cadence, not hammered every pass.
            _last_remote_dft_reap = now
        return struct_relax.reap_stale_containers()
    except Exception:  # pragma: no cover - defensive
        log.warning("sweeper: reap_stale_containers raised", exc_info=True)
        return 0


# ── unpark phase (parked-leaf-recovery, docs/backlog/
#    parked-leaf-recovery.md) ─────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _ParkedLeaf:
    """One ``child-failed:*``-latched todo candidate for the ``unpark``
    phase, identified before the locked re-verify + transition."""

    ref_id: int


def _enumerate_parked_leaves(store: Store, *, limit: int) -> list[_ParkedLeaf]:
    """Find live todos carrying an open ``child-failed:*`` tag that are
    eligible for the ``unpark`` phase — same non-terminal-status exclusion
    as ``nursery._detect_child_failed_parked``, minus any leaf already
    carrying ``child-failed-final`` (a terminal park this phase never
    revisits — see the module docstring)."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value LIKE 'child-failed:%%'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             ORDER BY r.ref_id
             LIMIT %s
            """,
            (list(_UNPARK_TERMINAL_STATUSES), limit),
        ).fetchall()
    return [_ParkedLeaf(ref_id=int(r[0])) for r in rows]


#: Initializes ``meta.last_parked_at`` to ``now()`` the first time the
#: phase sees this leaf without one already tracked — "refreshed when the
#: pass first sees a new park" (see the module docstring): a successful
#: unpark clears the key (below) so the NEXT park re-initializes it fresh
#: rather than measuring cool-down against a stale prior park.
_INIT_LAST_PARKED_SQL = """
    UPDATE refs
       SET meta = jsonb_set(
             COALESCE(meta, '{}'::jsonb), '{last_parked_at}', to_jsonb(now()), true
           )
     WHERE ref_id = %s
       AND NOT (meta ? 'last_parked_at')
"""

#: Atomic bump of ``meta.unpark_attempts`` + clear of ``last_parked_at``
#: (the just-completed park cycle is over) — mirrors ``_job_bubble.
#: _bump_orphan_retry_count``'s single ``UPDATE … RETURNING`` shape.
_BUMP_UNPARK_ATTEMPTS_SQL = """
    UPDATE refs
       SET meta = (meta - 'last_parked_at') || jsonb_build_object(
             'unpark_attempts', COALESCE((meta->>'unpark_attempts')::int, 0) + 1
           )
     WHERE ref_id = %s
 RETURNING (meta->>'unpark_attempts')::int
"""


def _unpark_cooldown_hours(attempts: int) -> float:
    """12h · 2ᴺ for attempt N — 12h, 24h, 48h for attempts 0/1/2 (the only
    values that matter: attempts >= :data:`UNPARK_CAP` never reach this,
    the leaf latches ``child-failed-final`` instead)."""
    return _UNPARK_BASE_COOLDOWN_HOURS * (2**attempts)


def _transient_retry_after(conn: Connection, ref_id: int) -> datetime | None:
    """The transient short-circuit's wake time for one parked leaf, or
    ``None`` when the exponential cool-down governs.

    Reads the jobs named by the leaf's live ``child-failed:<job_id>``
    tags (exactly the failures currently parking it — not historical
    children, whose stale ``retry_after`` must not re-arm anything). Only
    when EVERY such job exists and carries ``meta.retry_after`` is the
    park transient; one non-transient failure in the set means a
    human/planner decision is still owed and the normal cool-down
    applies. Returns the latest ``retry_after`` of the set."""
    if jobapi.on_run():
        ids = _parking_run_ids(conn, ref_id)
        if not ids or any(number is None for number in ids):
            return None
        runs = jobapi.runs(
            conn, jobapi.Where(ids=[number for number in ids if number is not None])
        )
        if len(runs) != len(ids):
            return None
        times = [_retry_time((run.data or {}).get("retry_after")) for run in runs]
        return (
            max(at for at in times if at is not None)
            if all(at is not None for at in times)
            else None
        )
    row = jobrow_history.transient_retry_history(conn, parent_id=ref_id)
    if row is None:
        return None
    with_retry, total, retry_after = int(row[0]), int(row[1]), row[2]
    if total == 0 or with_retry != total or retry_after is None:
        return None
    assert isinstance(retry_after, datetime)
    return retry_after


#: ``meta.failure_class`` of a job the candidate's own geometry validation
#: rejected (gr496915) — deterministic, so a retry cannot change the outcome.
#: Stamped by ``precis_pathway.seed_job``, which owns the narrow match.
INVALID_GEOMETRY_CLASS = "invalid-geometry"


def _autocatpath_engine_version() -> str:
    """The deployed autocatpath pin/rev — the same token
    ``quest.compute`` folds into every autocatpath idem key.

    Lazy import: ``precis.quest.compute`` imports THIS module for
    :data:`INVALID_GEOMETRY_CLASS`, so a module-level import would cycle.
    The token reads the pin floor from precis's own dist metadata, never
    the engine package itself — safe on a sweeper host with no autocatpath
    installed."""
    from precis.quest.compute import _autocatpath_engine_token

    return _autocatpath_engine_token()


def _deterministic_park_error(
    conn: Connection, ref_id: int
) -> tuple[str | None, str | None]:
    """``(error, engine_token)`` when EVERY job parking this leaf failed
    with :data:`INVALID_GEOMETRY_CLASS`, else ``(None, None)``.

    Same job set as :func:`_transient_retry_after` (the live
    ``child-failed:<job_id>`` tags). One job without the class means the
    park may still be retryable, so the normal cool-down governs.

    ``engine_token`` is the newest ``params.engine_token`` among the
    parking jobs — the autocatpath pin/rev stamped at mint
    (``quest.compute.dispatch_autocatpath``) that *produced* the failure
    (gr498683). ``None`` for jobs minted before the stamp existed."""
    if jobapi.on_run():
        ids = _parking_run_ids(conn, ref_id)
        if not ids or any(number is None for number in ids):
            return None, None
        runs = jobapi.runs(
            conn,
            jobapi.Where(
                ids=[number for number in ids if number is not None],
                data={"failure_class": INVALID_GEOMETRY_CLASS},
            ),
        )
        if len(runs) != len(ids):
            return None, None
        errors = [run.error for run in runs if run.error]
        engines = [
            str(run.params["engine_token"])
            for run in runs
            if (run.params or {}).get("engine_token")
        ]
        return max(errors) if errors else INVALID_GEOMETRY_CLASS, max(
            engines
        ) if engines else None
    row = jobrow_history.deterministic_failure_history(
        conn, failure_class=INVALID_GEOMETRY_CLASS, parent_id=ref_id
    )
    if row is None or int(row[1]) == 0 or int(row[0]) != int(row[1]):
        return None, None
    engine = str(row[3]) if row[3] else None
    return str(row[2] or INVALID_GEOMETRY_CLASS), engine


def _transition_unpark(store: Store, ref_id: int) -> str:
    """Lock one parked leaf, re-verify eligibility, and either unpark it,
    latch it terminal, or leave it (still cooling down / lost the race).

    Returns ``"unparked"`` (tags cleared, ``unpark_attempts`` bumped),
    ``"final"`` (hit :data:`UNPARK_CAP`, ``child-failed-final`` latched),
    ``"cooldown"`` (eligible but the escalating window hasn't elapsed),
    or ``"raced"`` (another worker already handled it, or the leaf no
    longer matches — status changed, tags cleared by a human, etc., between
    enumeration and lock).
    """
    with store.tx() as conn:
        row = conn.execute(
            """
            SELECT 1
              FROM refs r
             WHERE r.ref_id = %s
               AND r.kind = 'todo'
               AND r.retired_at IS NULL
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value LIKE 'child-failed:%%'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             FOR UPDATE OF r SKIP LOCKED
            """,
            (ref_id, list(_UNPARK_TERMINAL_STATUSES)),
        ).fetchone()
        if row is None:
            return "raced"

        conn.execute(_INIT_LAST_PARKED_SQL, (ref_id,))
        meta_row = conn.execute(
            "SELECT (meta->>'last_parked_at')::timestamptz, "
            "       COALESCE((meta->>'unpark_attempts')::int, 0) "
            "  FROM refs WHERE ref_id = %s",
            (ref_id,),
        ).fetchone()
        # The row is FOR-UPDATE-locked by the SELECT above (confirmed to
        # exist there) — this same-tx re-select against the same ref_id can
        # never come back empty; the assert is for mypy, not runtime safety.
        assert meta_row is not None
        last_parked_at, attempts = meta_row[0], int(meta_row[1])

        det_error, det_engine = _deterministic_park_error(conn, ref_id)
        if det_error is not None:
            # Record the engine rev that produced the deterministic failure
            # (the parking jobs' mint stamp; current pin as fallback for
            # pre-stamp jobs) so the engine-changed re-arm can release this
            # latch automatically once a fix deploys (gr498683).
            engine_version = det_engine or _autocatpath_engine_version()
            store.update_ref(
                ref_id,
                meta_patch={"parked_engine_version": engine_version},
                conn=conn,
            )
            store.add_tag(
                ref_id, Tag.open("child-failed-final"), set_by="system", conn=conn
            )
            store.append_event(
                ref_id,
                source="sweeper",
                event="unpark-final",
                payload={
                    "unpark_attempts": attempts,
                    "reason": "deterministic",
                    "error": det_error,
                    "engine_version": engine_version,
                },
                conn=conn,
            )
            return "final"

        if attempts >= UNPARK_CAP:
            store.add_tag(
                ref_id, Tag.open("child-failed-final"), set_by="system", conn=conn
            )
            store.append_event(
                ref_id,
                source="sweeper",
                event="unpark-final",
                payload={"unpark_attempts": attempts, "cap": UNPARK_CAP},
                conn=conn,
            )
            return "final"

        cooldown_hours = _unpark_cooldown_hours(attempts)
        retry_after = _transient_retry_after(conn, ref_id)
        if retry_after is not None:
            # Transient park (every parking job stamped retry_after):
            # the stamp IS the cool-down, in both directions — earlier
            # than 12h·2ᴺ once passed, and binding while still ahead.
            if datetime.now(UTC) < retry_after:
                return "cooldown"
        elif last_parked_at is None or datetime.now(UTC) - last_parked_at < timedelta(
            hours=cooldown_hours
        ):
            return "cooldown"

        remove_child_failed_tags(store, ref_id, conn=conn)
        store.remove_tag(ref_id, Tag.open("halt:orphan-retry-cap"), conn=conn)
        new_attempts_row = conn.execute(_BUMP_UNPARK_ATTEMPTS_SQL, (ref_id,)).fetchone()
        new_attempts = int(new_attempts_row[0]) if new_attempts_row else attempts + 1
        store.append_event(
            ref_id,
            source="sweeper",
            event="unparked",
            payload={
                "unpark_attempts": new_attempts,
                "cooldown_hours": cooldown_hours,
                "via": "retry_after" if retry_after is not None else "cooldown",
            },
            conn=conn,
        )
    return "unparked"


def _enumerate_engine_mismatch_latched(
    store: Store, *, engine_version: str, limit: int
) -> list[_ParkedLeaf]:
    """``child-failed-final`` leaves whose recorded failure engine
    (``meta.parked_engine_version``) differs from the deployed engine —
    deterministic latches that deserve a fresh try under the new rev
    (gr498683). A leaf with no stamp can't be compared, so it keeps the
    human-only latch it had before this release condition existed."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id
              FROM refs r
             WHERE r.kind = 'todo'
               AND r.retired_at IS NULL
               AND r.meta ? 'parked_engine_version'
               AND r.meta->>'parked_engine_version' <> %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             ORDER BY r.ref_id
             LIMIT %s
            """,
            (engine_version, list(_UNPARK_TERMINAL_STATUSES), limit),
        ).fetchall()
    return [_ParkedLeaf(ref_id=int(r[0])) for r in rows]


def _transition_engine_rearm(store: Store, ref_id: int, *, engine_version: str) -> str:
    """Release one deterministically-latched leaf whose failure engine is
    stale: strip the latch + every ``child-failed:*`` bubble and reset the
    retry bookkeeping, exactly like an autonomous unpark — the next
    dispatch re-mints under the new engine. Returns ``"unparked"`` or
    ``"raced"`` (tag/meta changed between enumeration and lock)."""
    with store.tx() as conn:
        row = conn.execute(
            """
            SELECT r.meta->>'parked_engine_version'
              FROM refs r
             WHERE r.ref_id = %s
               AND r.kind = 'todo'
               AND r.retired_at IS NULL
               AND r.meta ? 'parked_engine_version'
               AND r.meta->>'parked_engine_version' <> %s
               AND EXISTS (
                     SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                      WHERE rt.ref_id = r.ref_id
                        AND t.namespace = 'OPEN'
                        AND t.value = 'child-failed-final'
                   )
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
             FOR UPDATE OF r SKIP LOCKED
            """,
            (ref_id, engine_version, list(_UNPARK_TERMINAL_STATUSES)),
        ).fetchone()
        if row is None:
            return "raced"
        old_engine = str(row[0])

        remove_child_failed_tags(store, ref_id, conn=conn)
        store.remove_tag(ref_id, Tag.open("child-failed-final"), conn=conn)
        store.remove_tag(ref_id, Tag.open("halt:orphan-retry-cap"), conn=conn)
        # Fresh budget under the new engine: drop the park cycle and the
        # version stamp outright (absent == 0 attempts, as everywhere else).
        conn.execute(
            "UPDATE refs SET meta = meta - 'parked_engine_version' "
            "                 - 'unpark_attempts' - 'last_parked_at' "
            "WHERE ref_id = %s",
            (ref_id,),
        )
        store.append_event(
            ref_id,
            source="sweeper",
            event="unparked",
            payload={
                "unpark_attempts": 0,
                "via": "engine-changed",
                "engine_version": old_engine,
                "new_engine_version": engine_version,
            },
            conn=conn,
        )
    return "unparked"


def _run_unpark_pass(store: Store, *, limit: int) -> int:
    """Run the ``unpark`` phase over up to ``limit`` candidates.

    Per-leaf wrapped so one leaf raising (a genuinely unexpected bug, not
    a lost race — that's the ordinary ``"raced"`` return) can't abort the
    rest of the sweep, mirroring :func:`_reap_dead_node_orphans`. Returns
    the count actually unparked (``"final"``/``"cooldown"``/``"raced"``
    outcomes are not counted — only a genuine autonomous re-arm is).
    """
    n = 0
    # Engine-changed re-arm (gr498683): a leaf latched ``child-failed-final``
    # for a DETERMINISTIC failure carries the engine rev that produced it
    # (``meta.parked_engine_version``); when the deployed engine moves, the
    # cause it was parked for may be fixed — release it automatically
    # instead of leaving the latch set forever.
    try:
        engine_version = _autocatpath_engine_version()
    except Exception:  # pragma: no cover - dist metadata absent
        engine_version = ""
    if engine_version:
        for leaf in _enumerate_engine_mismatch_latched(
            store, engine_version=engine_version, limit=limit
        ):
            try:
                outcome = _transition_engine_rearm(
                    store, leaf.ref_id, engine_version=engine_version
                )
            except Exception:  # pragma: no cover - defensive
                log.warning(
                    "sweeper: engine re-arm for todo #%d raised",
                    leaf.ref_id,
                    exc_info=True,
                )
                continue
            if outcome == "unparked":
                n += 1
                log.info(
                    "sweeper: todo #%d unlatched — engine changed (now %s), retrying",
                    leaf.ref_id,
                    engine_version,
                )
    candidates = _enumerate_parked_leaves(store, limit=limit)
    for leaf in candidates:
        try:
            outcome = _transition_unpark(store, leaf.ref_id)
        except Exception:  # pragma: no cover - defensive
            log.warning(
                "sweeper: unpark for todo #%d raised", leaf.ref_id, exc_info=True
            )
            continue
        if outcome == "unparked":
            n += 1
            log.info("sweeper: todo #%d autonomously unparked", leaf.ref_id)
        elif outcome == "final":
            log.warning(
                "sweeper: todo #%d hit unpark cap %d — latched "
                "child-failed-final, human unpark required",
                leaf.ref_id,
                UNPARK_CAP,
            )
    return n


#: Job types whose claim-orphaned rows terminalize as ``cancelled`` instead of
#: ``failed`` — perpetual loops with a reconciler that reads the rest status
#: (see :func:`_transition_to_failed`'s docstring). Keyed on job_type, not
#: executor: other coordinator campaigns keep failed + bubble semantics.
_SWEEP_CANCEL_JOB_TYPES = frozenset({"quest_tick"})


def _transition_to_failed(
    store: Store, orphan: _Orphan, threshold_hours: float
) -> bool:
    """Lock the job ref, re-verify state, write the terminal STATUS + swept tag.

    The terminal status depends on who owns recovery. Ordinary rows get
    ``STATUS:failed`` — an executor death the parent should hear about
    (bubble). **Perpetual-loop rows (:data:`_SWEEP_CANCEL_JOB_TYPES`,
    today just ``quest_tick``) get ``STATUS:cancelled``**: a claim-orphaned
    quest loop died *externally* — deploy SIGKILL, host loss — not by its
    own tick budget, and ``quest/loop.py``'s
    ``_failed_rest_cooldown_active`` reads a ``failed`` rest as "the tick
    is broken, back off exponentially". Sweeping those to ``failed``
    therefore put every quest on an escalating re-mint cooldown for a death
    a deploy inflicted (2026-08-12 incident: two deploy SIGKILLs → 4 quest
    loops swept ``failed`` → ~3 h stall, manual reconcile to unblock).
    ``cancelled`` is the reconciler's own reap semantics
    (``reaped:reboot-orphan``) — re-mint immediately. No failure bubble for
    a cancelled row either: cancellation is not a failure, the loops are
    unparented, and loop reconcile owns the recovery. Deliberately keyed on
    ``job_type``, not ``executor == 'coordinator'``: other coordinator
    campaigns (e.g. ``dft_campaign``) have parent todos that DO want the
    ``child-failed`` bubble and no rest-backoff reader.

    Returns ``True`` on successful transition, ``False`` on race
    (someone else held the row, or the status changed between
    enumeration and lock).
    """
    cancel = (orphan.meta or {}).get("job_type") in _SWEEP_CANCEL_JOB_TYPES
    status = "cancelled" if cancel else "failed"
    with store.tx() as conn:
        if jobapi.on_run():
            now = datetime.now(UTC)
            reason = f"sweeper: {status} claim-orphaned job — running since {orphan.running_since.isoformat()} past the {threshold_hours:g}h threshold with a dead lease"
            changed = sweep_runs.fail_dead_leases(
                conn,
                now=now,
                limit=1,
                error=reason,
                state=status,
                where=jobapi.Where(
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
        row = jobrow_transition.fail_expired_running(
            conn, job_id=orphan.ref_id, grace=f"{threshold_hours} hours"
        )
        if row is None:
            return False
        # Replace STATUS:running with the terminal status in one shot.
        # replace_prefix=True nukes any other STATUS:* on this ref
        # (there should only be one, but defensively cover races).
        store.add_tag(
            orphan.ref_id,
            Tag.closed("STATUS", status),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        # Mark *why* it failed so the operator / downstream consumers
        # can distinguish a sweeper transition from an executor
        # failure. Open tag (non-closed) keeps it searchable as a
        # filter.
        store.add_tag(
            orphan.ref_id,
            Tag.open("swept:claim-orphaned"),
            set_by="system",
            conn=conn,
        )
        # The reason goes where a reader of the job record looks —
        # ``meta.error`` plus a ``job_event`` chunk — not only in the
        # append-only events log. jo504632 (gr508162) died this way and
        # its chunk stream held nothing but wake_runner re-queues.
        reason = (
            f"sweeper: {status} claim-orphaned job — STATUS:running since "
            f"{orphan.running_since.isoformat()} past the "
            f"{threshold_hours:g}h threshold with a null or expired lease; "
            "the claiming slice ended without persisting a result "
            "(crash, kill or host loss)"
        )
        set_meta(conn, orphan.ref_id, error=reason)
        append_chunk(store, orphan.ref_id, JOB_EVENT_KIND, reason, conn=conn)
        store.append_event(
            orphan.ref_id,
            source="sweeper",
            event="job-swept",
            payload={
                "running_since": orphan.running_since.isoformat(),
                "swept_at": datetime.now(UTC).isoformat(),
                "threshold_hours": threshold_hours,
                "cause": "claim-orphaned",
                "status": status,
            },
            conn=conn,
        )
        # Refund the crashed job's resource reservation (slice 6c) — the
        # sweeper writes the terminal STATUS directly rather than via
        # ``set_status``, so it releases the slots itself. Idempotent: a
        # no-op if the job reserved nothing.
        release_job_reservation(conn, orphan.ref_id)
    # Bubble runs in its own transaction so the parent's tag write
    # is durable even if the caller's loop crashes mid-rotation. The
    # bubble helper is idempotent (re-applying the same
    # ``child-failed:<job>`` tag is a no-op), so the explicit call
    # doesn't race with anything the JobHandler.tag path may do
    # later if the operator re-tags by hand. A cancelled perpetual-loop row
    # never bubbles: cancellation is not a failure, and the quest-loop
    # reconciler (not a parent todo) owns its recovery.
    if not cancel:
        bubble_job_failure(store, orphan.ref_id)
    # Immediate active reap (gripe 50905) — kill the job's container (by the
    # naming convention its executor/job_type uses), instead of leaving an
    # orphaned OS process/container for a lazy per-boot reconcile.
    _kill_job_container(orphan.ref_id, orphan.meta)
    return True


__all__ = ["STUCK_JOB_HOURS", "UNPARK_CAP", "run_sweeper_pass"]
