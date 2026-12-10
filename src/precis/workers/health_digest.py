"""``health_digest`` — the slow-rot liveness net.

Design: `me691477` Layer 2. Nursery owns the
*critical* page-immediately lane; this pass owns the slower "quiet for
suspiciously long" lane — info/warn only, pushed (not polled).

**SQL-first, zero LLM** — deterministic queries + a pure-template body (an
LLM-fleet outage is one of the things this must still report); no ``llm``
import anywhere, enforced by ``tests/workers/test_health_digest.py``.

:func:`run_health_digest_pass`, per fire:

1. **Evaluate every check** (:func:`_evaluate_checks`), three sources:
   * **Curated Layer-1 outcome checks** (:data:`_FRESHNESS_CHECKS` + bespoke
     functions) — ~15 end-to-end outcomes with budgets. ``chunks_embedded``/
     ``chunks_keyworded`` are **idle-aware** (empty backlog = healthy
     regardless of last-run age; a non-draining one past budget isn't),
     reusing :func:`precis.health_checks.compute_backlog_counts` — same
     computation ``/status`` renders. A fresh ``last_ts`` only proves
     writes happen (gr506753), so a non-empty backlog's ok verdict is
     **rate gated** on windowed drain-vs-inflow probes, per queue:
     ``embed`` (via ``embed_backlog_rates``) alerts only on a real
     problem (gr827369) — drain time past the 2h budget, or growth in
     the budget window AND in the disjoint hours before it inside
     ``_SUSTAINED_GROWTH_HOURS``; inflow briefly edging past drain is a
     burst, not an alert. ``chunk_keywords`` (via
     ``keywords_backlog_rates``) keeps the net-rate rule (gr520236):
     inflow at or above drain, or an ETA past budget, is stale even with
     writes minutes old — ETA named in days. For
     ``chunk_keywords`` the pending count additionally splits fresh
     (``keywords IS NULL``) from version/``content_sha``-stale
     re-derives: the ETA gate governs the fresh half only, because the
     paced re-derive burn a ``KEYWORDS_VERSION`` bump re-queues is
     months-long BY DESIGN and only has to keep moving (gr796455 — a
     burn at ~140d ETA kept minting pipeline-stuck gripes).
     ``chunks_classified`` is idle-aware on
     the ``service_config`` gate instead: :func:`_classify_gate_enabled`
     (via :func:`_resolve_enabled_somewhere`, shared with Layer-2) reads
     "disabled by config" rather than stale-forever when the default-OFF
     ``classify`` pass is off. Gated-on but past budget, it's ALSO
     idle-aware on the eligible pool (gr331492): :func:`_classify_pool_empty`
     mirrors ``classify.py``'s own claim predicate inline and reads
     "backlog drained" once the corpus backfill completes, rather than
     re-filing a pipeline-stuck gripe against a pass that finished its work.
     ``lanes_idle_beside_queue`` flags a job executor with old queued work
     and no claim in an hour (:func:`precis.health_checks.idle_lanes`).
     ``tool_latency`` / ``tool_latency_regressed`` read the ``tool_calls``
     ledger (:func:`precis.health_checks.tool_latency`, the rollup
     ``precis-status`` shows): a verb/kind p95 over its budget, or more
     than double its trailing-week p95. The budget finding fans out one
     row per breaching pair (fingerprint ``tool_latency/<verb>/<kind>``)
     so each pairing carries its own alert + tracker, its detail showing
     the per-serving-endpoint breakdown (off ``session_id``, not the
     self-declared ``client``) plus the p95 of other pairs' calls that
     overlapped the slow ones — the evidence that separates the pair's
     own handler path from shared-resource waits (gr728789).
     ``endpoint_dark`` reads the same
     ledger per client label (:func:`precis.health_checks.endpoint_dark`,
     gr633497): a gap of at least 30 min following a busy hour while
     other calls kept landing. The hourly digest also reads completed
     gaps that started in the last two hours.
   * **Cadence staleness** (:func:`_cadence_staleness_checks`, derived) —
     every ``scheduler_leases`` row overdue past its *live*-resolved
     interval + margin; zero per-cadence config, so a new
     ``workers/scheduler.py`` cadence is watched automatically. Plus
     **never-seeded**: a registry cadence whose ``eligible`` gate
     short-circuits :func:`~precis.workers.scheduler.run_scheduler_pass`
     before ``claim_scheduler_lease`` never seeds a lease row — any
     :data:`CADENCES` entry (outside the ``materialize`` exemption) with no
     lease row anywhere flags ``<name>/never-seeded``.
   * **Layer-2 coherence** (:func:`_layer2_checks`, derived) — every
     registered ``PASS``/``ref_pass`` :class:`~precis.workers.registry.ServiceSpec`
     resolving enabled (structural ``default_profiles`` or a live
     ``service_config`` prio override) with zero ``worker_logs`` in 24h
     reads "intended-on but silent". Derived from registry ×
     ``service_config`` × ``worker_logs`` — a new pass needs zero edits here.
2. **Findings → alerts** (:func:`_sync_alerts`) — each non-``ok`` check
   raises ``kind='alert'`` under ``alert_source="watchdog:<group>"``, capped
   info/warn (nursery keeps critical); ``resolve_stale_alerts`` auto-closes
   whatever went fresh again, including a group with zero findings this eval.
   The fingerprint is the check's *pinned* failure id
   (:data:`_PINNED_FINGERPRINTS` → :func:`check_fingerprint`), registered
   in :mod:`precis.alert_ids`, not ``CheckResult.name`` — so renaming a
   check never mints a new id. A data-derived finding instead carries its
   instance in an explicit ``CheckResult.fingerprint``
   (``tool_latency/<verb>/<kind>``), resolved against the alert-id
   registry's ``{var}`` patterns. The full check set is also persisted as a
   JSON snapshot (:data:`CHECKS_SNAPSHOT_KEY`) that :func:`health_panel`
   — rendered by ``get(kind='alert', id='/health')`` and the ``/status``
   Health sub-tab alike — reads with its
   age instead of re-running the ~30 s backlog aggregates, overlaying the
   cheap freshness probes live.
3. **Remediation router** (:func:`_route_findings`) — a still-open
   ``watchdog:<group>`` alert older than its class's self-heal budget gets
   one condition-linked ``kind='gripe'`` (dedup key: a
   ``watchdog-condition: <source>/<fingerprint>`` marker line, re-scanned
   every eval), filed at ``meta.dispatch_score``
   :data:`~precis.workers.auto_gripe.AUTO_SCORE`
   (:data:`~precis.workers.auto_gripe.CRIT_SCORE` for a critical alert —
   the prio column is human-only now, gr604593) and closed when
   the alert clears with a ``resolved: auto-closed:`` comment +
   ``STATUS:done`` (:mod:`precis.workers.auto_gripe`). Budgets by ``group``:
   ``cadence``→6h, ``coherence``→24h, ``discovery``→12h,
   else→24h-at-warn/never-at-info; ``meta`` (``alert_backlog_rot``) never
   gripes. Flood-capped at 3 new gripes/eval, over-cap retried next eval.
   No auto-restart/auto-fix — filing is the whole act;
   ``backlog_groom`` grooms gripes into ``fix_gripe`` todos.
4. **Embed-pipeline culprit diagnosis** (:func:`_diagnose_embed_pipeline`) —
   pure SQL, only when the ``embed`` backlog check is stale: names the first
   stuck stage in materializer → ``embed_batch`` jobs → ``job_inproc``
   slot-gated claim chain, or "all stages nominal". Feeds the check's
   detail line and the router's gripe body.
5. **Push policy** (:func:`_maybe_push`) — templated digest to
   ``PRECIS_OPS_ALERT_TARGET`` (dark if unset) when the daily heartbeat is
   due (``app_settings['health_digest:last_push']`` > 24h) or a check just
   went ``ok``→not-``ok``. An all-green daily push is the dead-man's proof
   the watchdog itself is alive; a routed finding gets a
   ``⛳ gripe filed:`` prefix.
6. **Dead-man ping** (:func:`_ping_deadman`) — GET
   ``PRECIS_DEADMAN_PING_URL`` (when set, via ``safe_fetch.safe_get``) after
   a successful eval — covers a total fleet/DB outage. SSRF-blocked for a
   private/loopback/LAN target (the guard targets agent-supplied URLs, not
   this operator-set constant) unless ``PRECIS_DEADMAN_ALLOW_PRIVATE=1``
   (:func:`_ping_deadman_private`). See ``docs/runbooks/dead-mans-switch.md``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from precis.jobrows.history import ops as jobrow_history

if TYPE_CHECKING:
    from precis.workers.doctor_report import DoctorReport

from precis import alert_ids, health_checks, jobapi, migration_postchecks
from precis.alerts import (
    ACKED_SQL,
    STATE_OPEN,
    list_open_alerts,
    on_core,
    open_alert_sources,
    queue_ops_message,
    raise_alert,
    resolve_stale_alerts,
    stood_down,
)

# precis.nanopub.stale is the shared llm-free staleness predicate for a
# staged nanopub candidate (:func:`_check_nanopub_candidates_fresh` below);
# see that module's docstring for why ``nanopub.gates`` itself can't be
# imported here.
from precis.nanopub.stale import candidate_stale_reason
from precis.store import Store
from precis.workers._embed_jobs import targeted_embed_job_sql
from precis.workers.inbound_chase import inbound_chase_enabled
from precis.workers.registry import SERVICES, ServiceKind, ServiceSpec, all_services
from precis.workers.runner import BatchResult
from precis.workers.scheduler import CADENCES

log = logging.getLogger(__name__)

#: App-settings key holding the ISO-8601 UTC timestamp of the last digest
#: push (heartbeat OR degradation) — the whole "reuse app_settings, don't
#: invent a new throttle table" ask from the spec.
LAST_PUSH_KEY = "health_digest:last_push"

#: App-settings key holding the JSON snapshot of the last eval's full check
#: set (:func:`_store_checks_snapshot`) — what the agent-facing health
#: panel (:func:`health_panel`) reads instead of re-running the ~30 s of
#: backlog aggregates (`gr690110` D3).
CHECKS_SNAPSHOT_KEY = "health_digest:checks_snapshot"

#: The daily green-heartbeat cadence: push at least this often even when
#: every check is ``ok`` (the dead-man's-switch the push itself IS).
HEARTBEAT_INTERVAL_HOURS = 24.0

#: When set, GET this URL (via ``safe_fetch.safe_get``) after every
#: successful eval — a healthchecks.io-style external dead-man's-switch that
#: survives a total fleet/DB outage (nothing DB-mediated can report that).
#: Dark by default. See ``docs/runbooks/dead-mans-switch.md``.
DEADMAN_PING_URL_ENV = "PRECIS_DEADMAN_PING_URL"

#: Opt-in: set to ``"1"`` to permit a private/loopback/LAN
#: ``PRECIS_DEADMAN_PING_URL`` target — the default SSRF guard is built for
#: agent-supplied (untrusted) URLs and blocks those ranges outright, but a
#: self-hosted dead-man's-switch check often lives on the LAN. Dark by
#: default (blocked, not silently bypassed). See
#: ``docs/runbooks/dead-mans-switch.md``.
DEADMAN_ALLOW_PRIVATE_ENV = "PRECIS_DEADMAN_ALLOW_PRIVATE"

#: Layer-1/2/cadence severities are capped to these — nursery keeps the
#: ``critical`` page lane; this pass is the slow-rot digest.
_INFO = "info"
_WARN = "warn"

#: The ``links.relation`` values a findings→claims taproot evidence edge
#: carries (mirrors ``precis.taproot.hub.HUB_ROLES`` as a local literal, not
#: an import — same reasoning ``precis_web/routes/status.py`` gives for its
#: own ``_SPIN_LOOP_EVENTS_24H`` mirror: this pass must not grow a
#: dependency on the subsystems it watches just to read one threshold/tuple).
_TAPROOT_HUB_ROLES = ("establishes", "corroborates", "contradicts")


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One evaluated check — the common shape every check source returns."""

    group: str
    name: str
    status: str  # "ok" | "stale" | "unknown"
    detail: str
    severity: str  # "info" | "warn" — only meaningful when status != "ok"
    age_hours: float | None = None
    #: Explicit alert fingerprint for a *data-derived* finding — one check
    #: fanning out per instance (``tool_latency`` per breaching verb/kind
    #: pair). Must resolve to a registered rule in :mod:`precis.alert_ids`
    #: (its ``{var}`` pattern); ``None`` → the check's pinned fingerprint
    #: (:func:`check_fingerprint`). Fixed-name checks never set this — their
    #: id stability comes from :data:`_PINNED_FINGERPRINTS`.
    fingerprint: str | None = None

    @property
    def is_finding(self) -> bool:
        """``unknown`` (a check's own SQL failed) never raises an alert —
        the digest must not become its own false-alarm source."""
        return self.status == "stale"


def _hours_since(ts: datetime | None) -> float | None:
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return (datetime.now(UTC) - ts).total_seconds() / 3600.0


# ── Layer 1: curated outcome checks (simple freshness) ──────────────────

#: ``(key, group, sql, budget_hours, severity, what)`` — a plain "last
#: activity" probe run in one batch via
#: :func:`precis.health_checks.fetch_freshness_timestamps`. ``what`` is the
#: human phrase used in the rendered detail line. Budgets are the design
#: doc's pulse-probe-seeded values (§A "Layer 1 — Outcomes" of the folded
#: design — see module docstring), not guesses.
_FRESHNESS_CHECKS: tuple[tuple[str, str, str, float, str, str], ...] = (
    (
        "papers_ingested",
        "ingest",
        "SELECT max(created_at) FROM refs WHERE kind = 'paper' AND retired_at IS NULL",
        6.0,
        _WARN,
        "a new paper landing",
    ),
    (
        # gr204385: overridden to a non-finding "disabled by config" result
        # in _layer1_checks() when _classify_gate_enabled() is False — this
        # SQL/budget pair only governs the reading while the classify PASS
        # is actually turned on somewhere. Namespace is 'ROLE3' uppercase —
        # mirrors classify.py's OUTPUT_NAMESPACE (not imported, per this
        # module's don't-depend-on-what-it-watches convention, see
        # _TAPROOT_HUB_ROLES above); `tags.namespace` is CHECK-constrained
        # to `namespace = upper(namespace)`, so a lowercase literal here
        # could never match a row regardless of the gate — a second,
        # independent cause of "stale forever" gr204385 also fixes.
        "chunks_classified",
        "discovery",
        "SELECT max(ct.created_at) FROM chunk_tags ct "
        "JOIN tags t ON t.tag_id = ct.tag_id WHERE t.namespace = 'ROLE3'",
        12.0,
        _WARN,
        "a chunk classified (role3)",
    ),
    (
        "news",
        "ingest",
        "SELECT max(created_at) FROM refs WHERE kind = 'news' AND retired_at IS NULL",
        8.0,
        _WARN,
        "a news ref landing",
    ),
    (
        "morning_brief_cast",
        "reading",
        "SELECT max(ts) FROM worker_logs WHERE pass = 'briefing'",
        26.0,
        _WARN,
        "the morning briefing pass running",
    ),
    (
        # Probe the runner's structured BatchResult rows, not the
        # module's log lines: ``pass='cast_audio'`` is logger-derived, so
        # *every* ``precis.workers.cast_audio`` line refreshes it —
        # including the ``render failed`` warnings a failing draft emits
        # at least hourly for its whole 48h selection window. On the
        # weekly cast cadence that failure noise alone could keep the
        # check green indefinitely with zero narrations. ``ok>0`` lands
        # only on a publish (``cli/_worker_passes._cast_audio_pass``) —
        # same "last real output" shape the backlog checks' last-done
        # probe uses (``health_checks.compute_backlog_counts``).
        "cast_audio",
        "reading",
        "SELECT ts FROM worker_logs "
        "WHERE pass = 'runner' "
        "AND split_part(payload->>'handler', ':', 1) = 'cast_audio' "
        "AND COALESCE((payload->>'ok')::int, 0) > 0 "
        "ORDER BY ts DESC LIMIT 1",
        26.0,
        _WARN,
        "cast_audio narrating a cast",
    ),
)
# ``taproot_edges`` used to be a row here (bare ``max(links.created_at)``
# over the hub roles, 6h budget). It is now :func:`_check_taproot_edges`,
# input-aware like ``chunks_extracted`` — see that function for why.


#: Slack added to a recurring's longest cron gap: the schedule pass,
#: dispatch and the claude_inproc lane each add minutes between a tick
#: and the first output landing.
_SCHEDULE_SLACK_H = 2.0


def _recurring_budget(
    conn: Any, job_types: tuple[str, ...], floor_hours: float
) -> tuple[float, str]:
    """A freshness budget that follows the live recurring schedules driving
    ``job_types``: the longest gap between consecutive fires of ANY matching
    recurring over the past week plus slack, never below ``floor_hours``.

    The fires are UNIONED across recurrings rather than minimised
    per-schedule, because a lane can have more than one producer —
    ``cast_audio`` narrates both the Monday ``reading_brief`` and the
    Sunday ``meditation`` cast, so its output cadence is the union of the
    two schedules' fires, not either alone. This is the same bug class as
    gr479694 (news_poll moved 30m→daily, its fixed 8h budget then read a
    healthy cadence as an outage) and the 2026-10-12 weekly-cast
    reconcile (al481399/al481520: the reading-loop watches went
    daily→weekly and the fixed 26h budgets read a weekly lane as stale).

    No live (unpaused) recurring keeps the floor, so a removed or paused
    schedule still trips the check. Returns ``(budget, note)``; ``note``
    names the schedules in the detail line.
    """
    from precis.workers.schedule.parse import parse_schedule, ticks_since

    rows = conn.execute(
        """
        SELECT r.meta->'schedule'->>'cron'
          FROM refs r
         WHERE r.kind = 'todo' AND r.retired_at IS NULL
           AND r.meta->>'job_type' = ANY(%s)
           AND r.meta->'schedule' ? 'cron'
           AND NOT EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                    AND t.value = 'paused')
        """,
        (list(job_types),),
    ).fetchall()
    now = datetime.now(UTC)
    fires: list[datetime] = []
    crons: list[str] = []
    for (cron,) in rows:
        try:
            sched = parse_schedule({"cron": cron, "backfill_missed": True})
            fires.extend(ticks_since(now - timedelta(days=7), sched, now=now))
            # The wrap-around gap — last fire to the NEXT fire — is the
            # one that matters for a weekly-or-slower lane: two weekly
            # producers firing close together (the Sunday/Monday casts)
            # would otherwise read their small inter-fire gap as the
            # cadence. ticks_since's ~7-day walk cap bounds both calls.
            nxt = ticks_since(now, sched, now=now + timedelta(days=7))
            if nxt:
                fires.append(min(nxt))
        except Exception:
            log.warning(
                "health_digest: unparseable %s cron %r", "/".join(job_types), cron
            )
            continue
        crons.append(cron)
    if not crons:
        return floor_hours, f", no live {'/'.join(job_types)} schedule"
    fires.sort()
    if len(fires) < 2:
        # Slower than weekly: fewer than two fires inside the 14-day
        # combined walk, so the gap is at least a week.
        gap_h = 7 * 24.0
    else:
        gap_h = max((b - a).total_seconds() for a, b in pairwise(fires)) / 3600
    budget = max(floor_hours, gap_h + _SCHEDULE_SLACK_H)
    which = "/".join(job_types)
    label = "schedule" if len(crons) == 1 else "schedules"
    named = ", ".join(repr(c) for c in sorted(crons))
    return budget, f", {which} {label} {named}"


#: Freshness keys whose budget follows live recurring schedules instead
#: of the fixed floor — the job_types whose recurrings produce the lane's
#: output. ``card_forge`` is not a row in ``_FRESHNESS_CHECKS`` (it probes
#: the job lifecycle, not worker_logs): ``_check_card_forge`` calls
#: :func:`_recurring_budget` with its own job_type directly.
_SCHEDULE_BUDGET_JOBS: dict[str, tuple[str, ...]] = {
    "news": ("news_poll",),
    "cast_audio": ("reading_brief", "meditation"),
}


def _freshness_layer1(conn: Any) -> list[CheckResult]:
    probes = health_checks.fetch_freshness_timestamps(
        conn, [(key, sql) for key, _grp, sql, *_ in _FRESHNESS_CHECKS]
    )
    out: list[CheckResult] = []
    for key, group, _sql, budget_hours, severity, what in _FRESHNESS_CHECKS:
        note = ""
        budget_jobs = _SCHEDULE_BUDGET_JOBS.get(key)
        if budget_jobs is not None:
            try:
                # Savepoint: a failed lookup must not abort the shared
                # connection the remaining Layer-1 checks run on.
                with conn.transaction():
                    budget_hours, note = _recurring_budget(
                        conn, budget_jobs, budget_hours
                    )
            except Exception:
                log.exception("health_digest: %s budget lookup failed", key)
        probe = probes[key]
        if not probe.ok:
            out.append(
                CheckResult(group, key, "unknown", f"{what}: probe failed", severity)
            )
            continue
        age = _hours_since(probe.ts)
        if age is not None and age <= budget_hours:
            out.append(
                CheckResult(
                    group,
                    key,
                    "ok",
                    f"{what}: {age:.1f}h ago (budget {budget_hours:.0f}h{note})",
                    severity,
                    age,
                )
            )
            continue
        seen = f"{age:.1f}h ago" if age is not None else "never"
        out.append(
            CheckResult(
                group,
                key,
                "stale",
                f"{what}: last seen {seen} (budget {budget_hours:.0f}h{note})",
                severity,
                age,
            )
        )
    return out


# ── Layer 1: idle-aware backlog checks (embed / chunk_keywords) ─────────

#: The backlog key naming the embed queue specifically — the only backlog
#: check with a §F culprit diagnosis (:func:`_diagnose_embed_pipeline`)
#: behind it; ``chunk_keywords`` has no analogous stage chain.
_EMBED_BACKLOG_KEY = "embed"

#: The backlog key naming the chunk_keywords queue — the second queue the
#: net-rate gate covers (gr520236); kept named so the verdict can pick its
#: day-scale ETA rendering and its "keyworded" drain verb.
_KEYWORDS_BACKLOG_KEY = "chunk_keywords"

#: ``(backlog_key, group, budget_hours, severity, what)``
_BACKLOG_CHECKS: tuple[tuple[str, str, float, str, str], ...] = (
    (_EMBED_BACKLOG_KEY, "discovery", 2.0, _WARN, "chunks embedded"),
    (_KEYWORDS_BACKLOG_KEY, "discovery", 6.0, _WARN, "chunks keyworded"),
)

#: Past-tense verb each net-rate-gated backlog's detail line uses for its
#: drain rate ("N/h <verb> over <window>h") — the worker's own output
#: word. Keys absent here have no rate probe at all.
_BACKLOG_DRAIN_VERBS: dict[str, str] = {
    _EMBED_BACKLOG_KEY: "embedded",
    _KEYWORDS_BACKLOG_KEY: "keyworded",
}


def _idle_aware_backlog_checks(conn: Any, pool: Any) -> list[CheckResult]:
    """Idle-vs-stuck: an empty backlog is healthy no matter how stale the
    last batch is; a non-empty, non-draining one past budget is not.

    Reuses :func:`precis.health_checks.compute_backlog_counts` — the exact
    ``/status`` panel computation, so this is the same "one liveness truth"
    the web UI shows, not a second implementation that could drift.
    ``pool`` is where its hourly recount writes (:mod:`precis.backlog_cache`).
    """
    backlog = health_checks.compute_backlog_counts(conn, pool)
    out: list[CheckResult] = []
    for key, group, budget_hours, severity, what in _BACKLOG_CHECKS:
        row = backlog.get(key)
        if row is None or row.get("pending", -1) < 0:
            out.append(
                CheckResult(
                    group, key, "unknown", f"{what}: backlog query failed", severity
                )
            )
            continue
        pending = int(row["pending"])
        fresh = int(row.get("pending_fresh", pending))
        requeue = int(row.get("pending_stale", 0))
        age = _hours_since(row.get("last_ts"))
        if pending <= 0:
            out.append(
                CheckResult(
                    group, key, "ok", f"{what}: 0 pending (caught up)", severity, age
                )
            )
            continue
        if key == _KEYWORDS_BACKLOG_KEY and fresh <= 0:
            burn_age = _hours_since(row.get("rederive_last_ts"))
            if burn_age is None or burn_age > budget_hours:
                last_seen = f"{burn_age:.1f}h ago" if burn_age is not None else "never"
                out.append(
                    CheckResult(
                        group,
                        key,
                        "stale",
                        f"{what}: {requeue} re-derives pending, NOT draining "
                        f"(last re-derive {last_seen}, budget {budget_hours:.0f}h)",
                        severity,
                        burn_age,
                    )
                )
            else:
                out.append(
                    CheckResult(
                        group,
                        key,
                        "ok",
                        f"{what}: 0 fresh pending; {requeue} re-derives "
                        f"burning in the background (last re-derive {burn_age:.1f}h ago)",
                        severity,
                        burn_age,
                    )
                )
            continue
        if key == _KEYWORDS_BACKLOG_KEY:
            age = _hours_since(row.get("fresh_last_ts"))
        if age is not None and age <= budget_hours:
            # "Writes are fresh" is not "the backlog is shrinking"
            # (gr506753): steady embed_batch successes kept
            # ``chunk_embeddings.created_at`` minutes-fresh while inflow
            # outpaced drain and the backlog doubled — the recency test
            # alone read that as "draining" and the stall alert never
            # fired. Gate the ok verdict on windowed drain-vs-inflow
            # rates; the rule is per queue. embed alerts only on a real
            # problem (gr827369): drain time past budget, or growth in
            # the budget window AND in the disjoint hours before it —
            # a brief inflow bump over drain is not an alert.
            # chunk_keywords keeps the net-rate rule (gr520236: a
            # ~1.5M-deep backlog at ~7k/day drain keeps a fresh last_ts
            # while the honest ETA sits months out). A probe failure (or
            # no conn — tests) degrades to the recency verdict, never a
            # false alert.
            rates = (
                _backlog_rates(key, conn, budget_hours) if conn is not None else None
            )
            if rates is not None:
                net = (rates["drained"] - rates["inflow"]) / budget_hours
                if key == _EMBED_BACKLOG_KEY:
                    long_rates = (
                        _backlog_rates(key, conn, _SUSTAINED_GROWTH_HOURS)
                        if net <= 0
                        else None
                    )
                    detail = _embed_rate_verdict(
                        fresh,
                        net,
                        rates,
                        age,
                        budget_hours,
                        what,
                        verb=_BACKLOG_DRAIN_VERBS[key],
                        long_rates=long_rates,
                    )
                else:
                    detail = _net_rate_verdict(
                        fresh,
                        net,
                        rates,
                        age,
                        budget_hours,
                        what,
                        verb=_BACKLOG_DRAIN_VERBS[key],
                        eta_days=key == _KEYWORDS_BACKLOG_KEY,
                    )
                if detail is not None:
                    if key == _EMBED_BACKLOG_KEY:
                        detail += " — " + _diagnose_embed_pipeline(conn)
                    out.append(CheckResult(group, key, "stale", detail, severity, age))
                    continue
            burn = f"; {requeue} re-derives pending" if requeue else ""
            out.append(
                CheckResult(
                    group,
                    key,
                    "ok",
                    f"{what}: {fresh} pending, draining "
                    f"(last batch {age:.1f}h ago{burn})",
                    severity,
                    age,
                )
            )
            continue
        last_seen = f"{age:.1f}h ago" if age is not None else "never"
        queue = " fresh" if key == _KEYWORDS_BACKLOG_KEY else ""
        detail = (
            f"{what}: {fresh}{queue} pending, NOT draining "
            f"(last batch {last_seen}, budget {budget_hours:.0f}h)"
        )
        if key == _EMBED_BACKLOG_KEY:
            # §F coupling: name the first stuck stage in the materializer →
            # embed_batch → job_inproc chain right in the check's own
            # detail line (also reused verbatim by the router's
            # pipeline-stuck gripe body — see _router_nudge).
            detail += " — " + _diagnose_embed_pipeline(conn)
        out.append(CheckResult(group, key, "stale", detail, severity, age))
    return out


def _backlog_rates(key: str, conn: Any, budget_hours: float) -> dict[str, int] | None:
    """The drain-vs-inflow probe for a net-rate-gated backlog key.

    ``None`` for ungated keys and on probe failure alike — the caller
    degrades to the recency verdict in both cases (a broken probe must
    never mint a false alert). Call-time attribute lookup keeps the
    probes monkeypatchable in tests.
    """
    if key == _EMBED_BACKLOG_KEY:
        return health_checks.embed_backlog_rates(conn, window_hours=budget_hours)
    if key == _KEYWORDS_BACKLOG_KEY:
        return health_checks.keywords_backlog_rates(conn, window_hours=budget_hours)
    return None


#: Longer window over which a *small* embed backlog must keep growing
#: before it alerts (gr827369): inflow edging past drain for a couple of
#: hours is not a problem, growth across the window's disjoint stretches
#: is.
_SUSTAINED_GROWTH_HOURS = 6.0


def _still_growing_detail(
    what: str,
    pending: int,
    rates: dict[str, int],
    age: float,
    budget_hours: float,
    verb: str,
) -> str:
    """Report a keyword backlog with no positive net drain."""
    return (
        f"{what}: {pending} pending and still growing "
        f"(+{rates['inflow'] / budget_hours:.0f}/h inflow vs "
        f"{rates['drained'] / budget_hours:.0f}/h {verb} over "
        f"{budget_hours:.0f}h; last batch {age:.1f}h ago)"
    )


def _drain_eta_detail(
    what: str,
    pending: int,
    net_per_h: float,
    age: float,
    budget_hours: float,
    *,
    eta_days: bool,
) -> str:
    """Report the keyword backlog’s net drain ETA."""
    eta = pending / net_per_h
    eta_text = f"~{eta / 24:.0f}d" if eta_days else f"~{eta:.0f}h"
    return (
        f"{what}: {pending} pending, draining too slowly — "
        f"net -{net_per_h:.0f}/h puts the queue {eta_text} out "
        f"(budget {budget_hours:.0f}h; last batch {age:.1f}h ago)"
    )


def _net_rate_verdict(
    pending: int,
    net_per_h: float,
    rates: dict[str, int],
    age: float,
    budget_hours: float,
    what: str,
    *,
    verb: str,
    eta_days: bool = False,
) -> str | None:
    """The chunk_keywords net-rate verdict — a stale ``detail`` string,
    or ``None`` when the queue is genuinely on track to empty within
    budget.

    The check's contract ("empty or draining within ``budget_hours``",
    precis-health-digest-help) maps onto the measured net rate: backlog
    *growing or flat* (``net <= 0``) means it never drains; a positive
    net whose eta exceeds the budget is the same failure in slow motion.
    Both name the observed rates so the alert carries its own evidence.
    ``verb`` is the worker's drain word ("keyworded"); ``eta_days``
    renders the ETA in days for a queue whose honest ETA is months, not
    hours (gr520236).
    """
    if net_per_h <= 0:
        return _still_growing_detail(what, pending, rates, age, budget_hours, verb)
    if pending / net_per_h > budget_hours:
        return _drain_eta_detail(
            what, pending, net_per_h, age, budget_hours, eta_days=eta_days
        )
    return None


def _embed_rate_verdict(
    pending: int,
    net_per_h: float,
    rates: dict[str, int],
    age: float,
    budget_hours: float,
    what: str,
    *,
    verb: str,
    long_rates: dict[str, int] | None,
) -> str | None:
    """The embed backlog verdict (gr827369) — a stale ``detail`` string,
    or ``None`` when the queue is healthy.

    Alert only on a real problem: the backlog is *large* — its drain
    time (``pending`` over the measured gross drain rate) exceeds
    ``budget_hours`` — or it is *growing steadily*: the budget window
    shows net growth AND the disjoint earlier stretch of the
    ``long_rates`` window does too. Inflow merely edging past drain
    inside one short window is a burst, not a trend, and is not an
    alert. ``long_rates`` (rates over ``_SUSTAINED_GROWTH_HOURS``,
    covering the budget window) is consulted only in the small-and-not-
    shrinking state; the earlier stretch is derived by subtracting the
    budget window's counts, so a shrink-then-burst history reads as the
    burst it was.
    """
    drain_per_h = rates["drained"] / budget_hours
    if drain_per_h == 0:
        return (
            f"{what}: {pending} pending, no chunks {verb} over "
            f"{budget_hours:.0f}h (last batch {age:.1f}h ago)"
        )
    drain_time = pending / drain_per_h
    if drain_time > budget_hours:
        return (
            f"{what}: {pending} pending, {drain_time:.2f}h of drain work "
            f"at {drain_per_h:.1f}/h {verb} "
            f"(budget {budget_hours:.0f}h; last batch {age:.1f}h ago)"
        )
    if net_per_h <= 0 and long_rates is not None:
        earlier_inflow = long_rates["inflow"] - rates["inflow"]
        earlier_drained = long_rates["drained"] - rates["drained"]
        if rates["inflow"] > rates["drained"] and earlier_inflow > earlier_drained:
            hours = _SUSTAINED_GROWTH_HOURS
            return (
                f"{what}: {pending} pending, growing steadily over {hours:.0f}h "
                f"(+{long_rates['inflow'] / hours:.0f}/h inflow vs "
                f"{long_rates['drained'] / hours:.0f}/h {verb}; "
                f"last batch {age:.1f}h ago)"
            )
    return None


# ── §F coupling: embed-pipeline culprit diagnosis ────────────────────────

#: ``embed_batch`` is the only job_type this diagnosis reasons about — the
#: materializer → job → job_inproc chain §F actually built.
_DIAGNOSE_JOB_TYPE = "embed_batch"

#: The "recent activity" window for stage 1 (materializer minting) and
#: stage 3 (jobs succeeding/failing) — generous relative to the
#: materializer's 300s cadence and the embed check's own 2h budget, so a
#: single missed tick never misreads as "materializer silent".
_DIAGNOSE_WINDOW_HOURS = 6.0

#: A ``resource_slots`` row for ``embedder`` counts as "live" within this
#: many minutes of ``updated_at`` — mirrors the heartbeat's own 60s cadence
#: with the same order-of-magnitude margin ``_HOSTS_ALIVE_SILENCE_MIN``
#: uses for a host's heartbeat row (a probe hiccup must not misread as "no
#: capacity" the instant it's a few cycles stale).
_DIAGNOSE_SLOT_FRESH_MINUTES = 15


def _diagnose_embed_pipeline(conn: Any) -> str:
    """Name the first stuck stage in the §F materialize → ``embed_batch``
    jobs → ``job_inproc`` slot-gated claim chain — pure SQL, ~one short
    paragraph. Called only when the ``embed`` backlog check is already
    stale (:func:`_idle_aware_backlog_checks`), and by the router
    (:func:`_router_nudge`) when it files the pipeline-stuck gripe for
    that same finding — same string, both places.

    1. **Materializer minting?** Zero ``embed_batch`` jobs minted in the
       window ⇒ "materializer silent" (never logged) or "materializer
       failing: <error>" (its last ``worker_logs`` row was an ERROR).
    2. **Jobs claimable?** Jobs ARE being minted — queued but zero fresh
       ``resource_slots`` row for ``embedder`` fleet-wide ⇒ "no embedder
       capacity advertised (probe/daemon down?)".
    3. **Jobs succeeding?** Claimed jobs all failing, or running with none
       completing in the window ⇒ names that, with the last failure's
       error snippet when available.
    4. None of the above explains it ⇒ "all stages nominal — backlog may
       simply exceed drain rate" (still stale, still filed — honesty over
       false precision).

    Defensive like every other bespoke check in this module: a probe
    failure degrades to a short "unavailable" string rather than raising
    (never mind that its caller's own check has ALREADY gone stale by the
    time this runs — a broken diagnosis must not become a second alarm).
    """
    try:
        return _diagnose_embed_pipeline_inner(conn)
    except Exception:
        log.exception("health_digest: embed-pipeline diagnosis probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception(
                "health_digest: rollback after embed-pipeline diagnosis failed"
            )
        return "embed-pipeline diagnosis unavailable (probe failed)"


def _bulk_embed_runs(conn: Any, where: jobapi.Where) -> list[jobapi.Run]:
    """Exclude targeted memory work from corpus-backlog observations."""
    return [
        run
        for run in jobapi.runs(conn, where)
        if "memory_target" not in (run.params or {})
    ]


def _embed_mints_in_window(conn: Any) -> tuple[Any, ...] | None:
    if jobapi.on_run():
        since = datetime.now(UTC) - timedelta(hours=_DIAGNOSE_WINDOW_HOURS)
        runs = _bulk_embed_runs(
            conn, jobapi.Where(job_type=_DIAGNOSE_JOB_TYPE, since=since)
        )
        return (sum(run.created_at > since for run in runs),)
    else:
        return jobrow_history.embed_mints_in_window(
            conn,
            job_type=_DIAGNOSE_JOB_TYPE,
            window_hours=_DIAGNOSE_WINDOW_HOURS,
            targeted_embed_sql=targeted_embed_job_sql("meta"),
        )


def _queued_embed_jobs(conn: Any) -> tuple[Any, ...] | None:
    if jobapi.on_run():
        runs = _bulk_embed_runs(
            conn, jobapi.Where(job_type=_DIAGNOSE_JOB_TYPE, states=["queued"])
        )
        return (len(runs), min((run.created_at for run in runs), default=None))
    else:
        return jobrow_history.queued_embed_jobs(
            conn,
            job_type=_DIAGNOSE_JOB_TYPE,
            targeted_embed_sql=targeted_embed_job_sql(),
        )


def _embed_job_status_counts(conn: Any) -> tuple[Any, ...] | None:
    if jobapi.on_run():
        since = datetime.now(UTC) - timedelta(hours=_DIAGNOSE_WINDOW_HOURS)
        running = _bulk_embed_runs(
            conn, jobapi.Where(job_type=_DIAGNOSE_JOB_TYPE, states=["running"])
        )
        finished = _bulk_embed_runs(
            conn,
            jobapi.Where(
                job_type=_DIAGNOSE_JOB_TYPE,
                states=["succeeded", "failed"],
                time="finished_at",
                since=since,
            ),
        )
        return (
            len(running),
            sum(
                run.state == "succeeded"
                and run.finished_at is not None
                and run.finished_at > since
                for run in finished
            ),
            sum(
                run.state == "failed"
                and run.finished_at is not None
                and run.finished_at > since
                for run in finished
            ),
        )
    else:
        return jobrow_history.embed_job_status_counts(
            conn,
            job_type=_DIAGNOSE_JOB_TYPE,
            window_hours=_DIAGNOSE_WINDOW_HOURS,
            targeted_embed_sql=targeted_embed_job_sql(),
        )


def _latest_embed_error(conn: Any) -> tuple[Any, ...] | None:
    if jobapi.on_run():
        since = datetime.now(UTC) - timedelta(hours=_DIAGNOSE_WINDOW_HOURS)
        runs = _bulk_embed_runs(
            conn,
            jobapi.Where(
                job_type=_DIAGNOSE_JOB_TYPE,
                states=["failed"],
                time="finished_at",
                since=since,
            ),
        )
        runs = [run for run in runs if run.finished_at and run.finished_at > since]
        runs.sort(
            key=lambda run: (run.finished_at or run.created_at, run.id), reverse=True
        )
        if not runs:
            return None
        events = jobapi.history(conn, [runs[0].id], names=["job.event"], newest=1)
        return (events[0].payload.get("text") if events else None,)
    else:
        return jobrow_history.latest_embed_error(
            conn,
            job_type=_DIAGNOSE_JOB_TYPE,
            window_hours=_DIAGNOSE_WINDOW_HOURS,
            targeted_embed_sql=targeted_embed_job_sql(),
        )


def _diagnose_embed_pipeline_inner(conn: Any) -> str:
    # This diagnoses corpus backlog, so targeted memory work cannot establish
    # materializer activity or bulk progress (including its terminal outcomes).
    # Stage 1 — materializer minting?
    minted_row = _embed_mints_in_window(conn)
    minted_n = int(minted_row[0]) if minted_row else 0

    if minted_n == 0:
        last_log = conn.execute(
            "SELECT ts, level, message FROM worker_logs "
            "WHERE pass = 'materialize' ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        if last_log is None:
            return (
                "materializer silent — no worker_logs rows for pass=materialize "
                f"ever, and 0 {_DIAGNOSE_JOB_TYPE} jobs minted in "
                f"{_DIAGNOSE_WINDOW_HOURS:.0f}h (check the materialize "
                "scheduler cadence / PRECIS_MATERIALIZE_EMBED)"
            )
        ts, level, message = last_log
        age = _hours_since(ts)
        age_s = f"{age:.1f}h ago" if age is not None else "unknown"
        if level in ("ERROR", "CRITICAL"):
            return f"materializer failing: {(message or '')[:300]}"
        return (
            f"materializer silent {age_s} (last logged: "
            f"{(message or '')[:160]!r}), 0 {_DIAGNOSE_JOB_TYPE} jobs minted "
            f"in {_DIAGNOSE_WINDOW_HOURS:.0f}h"
        )

    # Stage 2 — jobs claimable? (jobs ARE minting — is a slot advertised?)
    queued_row = _queued_embed_jobs(conn)
    queued_n = int(queued_row[0]) if queued_row and queued_row[0] else 0
    oldest_queued = queued_row[1] if queued_row else None

    slots_row = conn.execute(
        "SELECT "
        "count(*) FILTER (WHERE updated_at > now() - (%(m)s || ' minutes')::interval), "
        "count(*) "
        "FROM resource_slots WHERE resource = 'embedder'",
        {"m": _DIAGNOSE_SLOT_FRESH_MINUTES},
    ).fetchone()
    fresh_slots = int(slots_row[0]) if slots_row and slots_row[0] else 0
    any_slots = int(slots_row[1]) if slots_row and slots_row[1] else 0

    if queued_n > 0 and fresh_slots == 0:
        stale_note = (
            f" ({any_slots} stale row(s) — last probe went unanswered)"
            if any_slots
            else " (no resource_slots row for embedder at all)"
        )
        oldest_age = _hours_since(oldest_queued)
        oldest_s = f"{oldest_age:.1f}h" if oldest_age is not None else "unknown"
        return (
            "no embedder capacity advertised (probe/daemon down?)"
            f"{stale_note} — {queued_n} {_DIAGNOSE_JOB_TYPE} job(s) queued, "
            f"oldest {oldest_s} old"
        )

    # Stage 3 — jobs succeeding?
    status_row = _embed_job_status_counts(conn)
    running_n, succeeded_n, failed_n = (
        (int(status_row[0]), int(status_row[1]), int(status_row[2]))
        if status_row
        else (0, 0, 0)
    )

    if failed_n > 0 and succeeded_n == 0:
        err_row = _latest_embed_error(conn)
        err = err_row[0][:300] if err_row and err_row[0] else "no error detail recorded"
        return f"jobs claimed but failing: {err}"

    if running_n > 0 and succeeded_n == 0:
        return (
            f"jobs running but none completing in {_DIAGNOSE_WINDOW_HOURS:.0f}h "
            f"({running_n} running now)"
        )

    return "all stages nominal — backlog may simply exceed drain rate"


# ── Layer 1: bespoke checks that don't fit the simple/backlog shapes ────

#: Budget for :func:`_check_chunks_extracted` — mirrors the retired
#: ``chunks_extracted`` freshness-check row's 6h budget.
_CHUNKS_EXTRACTED_BUDGET_HOURS = 6.0


def _check_chunks_extracted(conn: Any) -> CheckResult:
    """Extraction pipeline liveness: body rows only, input-aware.

    The original check read the newest ``chunks.created_at`` unfiltered —
    but ``card_forge``'s ``ord < 0`` card rewrites and the concept/glossary
    chunk writers also touch ``chunks`` on their own schedule, so one of
    *those* landing inside the budget window masked a genuinely stalled
    extraction pipeline (a missed alarm). Two fixes, both required:

    * **Body-row only** (``ord >= 0``) — the extraction pipeline's own
      output, not a synthesis pass's variant rows.
    * **Input-aware.** A bare "last body chunk was N hours ago" is
      indistinguishable from "no new paper has landed since" (healthy
      idle) without knowing whether there's been fresh input. So this is
      stale only when a paper landed more than budget ago that is
      *newer* than the newest body chunk (input arrived with nothing
      extracted for it since) — which, since that paper is both newer
      than the chunk and older than budget, already implies the chunk
      itself is older than budget too (checked once, not as two
      independent conditions). Quiet when no such paper exists — a quiet
      ingest pipeline is healthy, not stuck.
    """
    sql = """
        SELECT
            (SELECT max(created_at) FROM chunks WHERE ord >= 0) AS newest_chunk_ts,
            (SELECT max(r.created_at)
               FROM refs r
              WHERE r.kind = 'paper' AND r.retired_at IS NULL
                AND r.created_at < now() - (%(budget)s || ' hours')::interval
                AND r.created_at > COALESCE(
                      (SELECT max(created_at) FROM chunks WHERE ord >= 0),
                      '-infinity'::timestamptz)
            ) AS stale_input_ts
    """
    try:
        row = conn.execute(sql, {"budget": _CHUNKS_EXTRACTED_BUDGET_HOURS}).fetchone()
        newest_chunk_ts, stale_input_ts = (row[0], row[1]) if row else (None, None)
    except Exception:
        log.exception("health_digest: chunks_extracted probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after chunks_extracted probe failed")
        return CheckResult(
            "ingest",
            "chunks_extracted",
            "unknown",
            "a chunk being extracted: probe failed",
            _WARN,
        )
    age = _hours_since(newest_chunk_ts)
    if stale_input_ts is None:
        seen = f"{age:.1f}h ago" if age is not None else "never"
        return CheckResult(
            "ingest",
            "chunks_extracted",
            "ok",
            f"a chunk being extracted: {seen} "
            "(idle — no new paper input pending extraction)",
            _WARN,
            age,
        )
    return CheckResult(
        "ingest",
        "chunks_extracted",
        "stale",
        f"a chunk being extracted: last body chunk {age:.1f}h ago "
        f"(budget {_CHUNKS_EXTRACTED_BUDGET_HOURS:.0f}h) while a paper landed "
        f"{_hours_since(stale_input_ts):.1f}h ago with nothing extracted since",
        _WARN,
        age,
    )


#: Budget for :func:`_check_taproot_edges` — the retired freshness row's
#: own 6h, kept for overdue eligible work with no recent edge progress.
_TAPROOT_EDGES_BUDGET_HOURS = 6.0


def _check_taproot_edges(conn: Any) -> CheckResult:
    """Overdue chase work without edge progress; quiet empty queues are healthy.

    Mirrors ``chase.claim_tracing_findings`` and its default 60/1440-minute
    backoff, without row locks or importing the worker's model hooks. Queue
    parity is fixture-tested. Neither output silence nor a new canonical
    hub proves chase has work: real hubs are explicitly not chase inputs.
    Age from queue entry / last progress / backoff expiry, not just ref
    creation, so intentional cooldowns do not become false stalls. Failed
    or unknown activity never resets age; historical waiting expiries
    survive subsequent failures even though membership uses the last event.
    """
    sql = """
        WITH candidates AS (
            SELECT GREATEST(
                       r.created_at, queue.entered_at, progress.eligible_since
                   ) AS eligible_since,
                   last_chase.event,
                   last_chase.ts + LEAST(60 * POWER(2,
                       LEAST(GREATEST(wait_run.waits - 1, 0), 60)),
                       1440) * INTERVAL '1 minute' AS waiting_until
              FROM refs r
              JOIN LATERAL (
                  SELECT max(rt.created_at) AS entered_at
                    FROM ref_tags rt JOIN tags t USING (tag_id)
                   WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                     AND t.value IN ('tracing', 'acquiring')
              ) queue ON queue.entered_at IS NOT NULL
              LEFT JOIN LATERAL (
                  SELECT e.event, e.ts FROM ref_events e
                   WHERE e.ref_id = r.ref_id AND e.source = 'chase'
                   ORDER BY e.ts DESC LIMIT 1
              ) last_chase ON TRUE
              LEFT JOIN LATERAL (
                  SELECT count(*)::int AS waits FROM ref_events e
                   WHERE e.ref_id = r.ref_id AND e.source = 'chase'
                     AND e.event = 'waiting'
                     AND e.ts > COALESCE(
                         (SELECT max(e2.ts) FROM ref_events e2
                           WHERE e2.ref_id = r.ref_id AND e2.source = 'chase'
                             AND e2.event <> 'waiting'),
                         '-infinity'::timestamptz)
              ) wait_run ON TRUE
              LEFT JOIN LATERAL (
                  -- Age is separate from membership: only semantic progress
                  -- or an actual cooldown expiry opens a fresh age budget.
                  SELECT max(transition_at) AS eligible_since
                    FROM (
                        SELECT CASE WHEN event = 'advanced' THEN ts
                                    WHEN event = 'waiting' THEN
                                        ts + LEAST(60 * POWER(2,
                                            LEAST(GREATEST(waits - 1, 0), 60)),
                                            1440) * INTERVAL '1 minute'
                               END AS transition_at
                          FROM (
                              SELECT event, ts,
                                     count(*) FILTER (WHERE event = 'waiting')
                                         OVER (PARTITION BY run ORDER BY ts) AS waits
                                FROM (
                                    SELECT event, ts,
                                           max(ts) FILTER (WHERE event <> 'waiting')
                                               OVER (ORDER BY ts) AS run
                                      FROM ref_events
                                     WHERE ref_id = r.ref_id AND source = 'chase'
                                ) history
                               -- Match the worker's strict ts > last non-wait
                               -- rule, including equal-timestamp peers.
                               WHERE run IS NULL OR ts > run
                                  OR event <> 'waiting'
                          ) waiting_runs
                    ) transitions
                   WHERE transition_at <= now()
              ) progress ON TRUE
             WHERE r.kind = 'finding' AND r.retired_at IS NULL
               AND NOT (
                   EXISTS (SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                            WHERE rt.ref_id = r.ref_id AND t.namespace = 'TAPROOT'
                              AND t.value = 'claim')
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                        WHERE rt.ref_id = r.ref_id AND t.namespace = 'TAPROOTCASCADE')
               )
        ), eligible AS (
            SELECT eligible_since FROM candidates
             WHERE NOT COALESCE(event = 'waiting' AND waiting_until > now(), FALSE)
        )
        SELECT
            (SELECT max(created_at) FROM links
              WHERE relation = ANY(%(roles)s::text[])) AS newest_edge_ts,
            count(*) AS eligible_count, min(eligible_since) AS oldest_eligible
          FROM eligible
    """
    params = {"roles": list(_TAPROOT_HUB_ROLES)}
    try:
        row = conn.execute(sql, params).fetchone()
        newest_edge_ts, eligible_count, oldest_eligible = row
    except Exception:
        log.exception("health_digest: taproot_edges probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after taproot_edges probe failed")
        return CheckResult(
            "knowledge",
            "taproot_edges",
            "unknown",
            "a findings→claims taproot edge: probe failed",
            _WARN,
        )
    age = _hours_since(newest_edge_ts)
    seen = f"{age:.1f}h ago" if age is not None else "never"
    if eligible_count == 0:
        return CheckResult(
            "knowledge",
            "taproot_edges",
            "ok",
            f"a findings→claims taproot edge: {seen} (idle: 0 eligible)",
            _WARN,
            age,
        )
    oldest_age = _hours_since(oldest_eligible)
    stale = (
        oldest_age is not None
        and oldest_age > _TAPROOT_EDGES_BUDGET_HOURS
        and (age is None or age > _TAPROOT_EDGES_BUDGET_HOURS)
    )
    return CheckResult(
        "knowledge",
        "taproot_edges",
        "stale" if stale else "ok",
        f"a findings→claims taproot edge: last edge {seen}; "
        f"{eligible_count} eligible, oldest waiting {oldest_age:.1f}h "
        f"(budget {_TAPROOT_EDGES_BUDGET_HOURS:.0f}h)",
        _WARN,
        age,
    )


def _last_card_forge_success(conn: Any) -> tuple[Any, ...] | None:
    if jobapi.on_run():
        groups = jobapi.count(
            conn, jobapi.Where(job_type="card_forge", states=["succeeded"])
        )
        return (groups[0].newest_finished,)
    else:
        return jobrow_history.last_card_forge_success(conn)


def _agent_completion_counts(conn: Any) -> tuple[Any, ...]:
    if jobapi.on_run():
        since = datetime.now(UTC) - timedelta(hours=6)
        counts = {
            group.key[0]: group.n
            for group in jobapi.count(
                conn,
                jobapi.Where(
                    executor="claude_inproc",
                    states=["succeeded", "failed"],
                    time="finished_at",
                    since=since + datetime.resolution,
                ),
                by=["state"],
            )
        }
        return (counts.get("succeeded", 0), counts.get("failed", 0))
    else:
        return jobrow_history.agent_completion_counts(conn)


def _latest_garden_run(conn: Any) -> tuple[Any, ...] | None:
    if jobapi.on_run():
        runs = jobapi.runs(conn, jobapi.Where(job_type="graph_garden"), limit=1)
        return (runs[0].id, runs[0].created_at, runs[0].state) if runs else None
    else:
        return jobrow_history.latest_garden_run(conn)


def _check_card_forge(conn: Any) -> CheckResult:
    """Last successful ``card_forge`` job (a ``job_type``, not a worker
    pass — no ``worker_logs`` pass name to key off, so read the job
    lifecycle directly)."""

    try:
        row = _last_card_forge_success(conn)
        ts = row[0] if row else None
    except Exception:
        log.exception("health_digest: card_forge probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after card_forge probe failed")
        return CheckResult(
            "reading", "card_forge", "unknown", "card-forge: probe failed", _WARN
        )
    budget_hours = 26.0
    note = ""
    try:
        # Savepoint: a failed lookup must not poison the caller's
        # connection the remaining checks run on.
        with conn.transaction():
            budget_hours, note = _recurring_budget(conn, ("card_forge",), budget_hours)
    except Exception:
        log.exception("health_digest: card_forge budget lookup failed")
    age = _hours_since(ts)
    if age is not None and age <= budget_hours:
        return CheckResult(
            "reading",
            "card_forge",
            "ok",
            f"card-forge: {age:.1f}h ago (budget {budget_hours:.0f}h{note})",
            _WARN,
            age,
        )
    seen = f"{age:.1f}h ago" if age is not None else "never"
    return CheckResult(
        "reading",
        "card_forge",
        "stale",
        f"card-forge: last succeeded {seen} (budget {budget_hours:.0f}h{note})",
        _WARN,
        age,
    )


def _check_claim_hub_dedup_index(conn: Any) -> CheckResult:
    """Every live claim hub (``TAPROOT:claim`` **and** ``STATUS:canonical``
    — see :func:`precis.taproot.canon.claim_hub_predicate_sql`; a
    ``finding`` carrying ``TAPROOT:claim`` alone is a chase-tree finding,
    not a hub) is reachable by claim dedup.

    :func:`precis.taproot.canon.block` ANN-retrieves candidate duplicates
    over hubs' ``finding_body`` (``ord=0``) embeddings. A hub missing that
    chunk — or holding one the embed pass hasn't vectorized — is *invisible*
    to dedup: it can never be returned as a near-duplicate, so a fresh mint
    of the same claim silently becomes a second hub. Nothing else surfaces
    that; the mint just succeeds.

    This is the invariant the 2026-08-19 audit lacked. Dedup then retrieved
    over ``card_combined`` (``ord=-1``), which no code path ever wrote for a
    hub, so coverage sat at 187/1,524 (12.3%) and every "no duplicates
    found" verdict in the corpus was vacuous — undetected for the whole life
    of the feature. **That 1,524 was the permissive ``TAPROOT:claim``-alone
    population** — 280 of those rows were chase-tree findings
    (``STATUS:established``/``dead_chain``/``multi_candidate``), never
    hubs; this check denominated against them too until 2026-08-20
    (``docs/backlog/claim-hub-definition-divergence.md``). The strict
    claim-hub count is 1,244. Coverage is the thing to watch, not the
    freshness of any one pass: the body chunk is written in ``mint_hub``'s
    own transaction, so a shortfall means either an embed backlog or a hub
    minted off-door.

    A small non-zero count is usually just embed lag on a fresh mint, hence
    ``warn`` rather than error; a persistent or growing count is a real
    correctness hole.

    Not imported from :mod:`precis.taproot.canon` — this module asserts
    (``tests/workers/test_health_digest.py::test_module_imports_no_llm``)
    that it carries no ``llm`` import, direct or transitive, and
    ``taproot.canon`` imports :mod:`precis.utils.llm.router`; the two tag
    literals are duplicated here instead (this module's existing
    convention — every other tag check here inlines its namespace/value
    literals rather than importing a constant, e.g. the ``STATUS`` checks
    above).
    """
    sql = """
        SELECT count(*) AS hubs,
               count(*) FILTER (WHERE ce.chunk_id IS NULL) AS unindexed
          FROM refs r
          LEFT JOIN chunks c ON c.ref_id = r.ref_id AND c.ord = 0
                            AND c.chunk_kind = 'finding_body'
                            AND c.retired_at IS NULL
          LEFT JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id
                                       AND ce.embedder = %s
                                       AND ce.status = 'ok'
         WHERE r.kind = 'finding' AND r.retired_at IS NULL
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND (rt.expires_at IS NULL OR rt.expires_at > now())
                    AND t.namespace = 'TAPROOT' AND t.value = 'claim'
               )
           AND EXISTS (
                 SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                  WHERE rt.ref_id = r.ref_id
                    AND t.namespace = 'STATUS' AND t.value = 'canonical'
               )
    """
    try:
        row = conn.execute(sql, (health_checks._EMBED_ARTIFACT,)).fetchone()
    except Exception:
        log.exception("health_digest: claim-hub dedup-index probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after dedup-index probe failed")
        return CheckResult(
            "taproot",
            "claim_hub_dedup_index",
            "unknown",
            "claim-hub dedup index: probe failed",
            _WARN,
        )
    hubs = int(row[0]) if row else 0
    unindexed = int(row[1]) if row else 0
    if hubs == 0:
        return CheckResult(
            "taproot",
            "claim_hub_dedup_index",
            "ok",
            "claim-hub dedup index: no hubs yet",
            _WARN,
        )
    if unindexed == 0:
        return CheckResult(
            "taproot",
            "claim_hub_dedup_index",
            "ok",
            f"claim-hub dedup index: {hubs}/{hubs} indexed",
            _WARN,
        )
    pct = 100.0 * (hubs - unindexed) / hubs
    return CheckResult(
        "taproot",
        "claim_hub_dedup_index",
        "stale",
        f"claim-hub dedup index: {unindexed} of {hubs} hubs unindexed "
        f"({pct:.1f}% covered) — those hubs cannot be returned as "
        f"duplicate candidates, so mints of the same claim will fork",
        _WARN,
    )


def _check_nanopub_candidates_fresh(conn: Any) -> CheckResult:
    """Staged nanopub candidates re-gated against the CURRENT mint rules.

    A ``nanopub_publish`` row is staged as ``candidate`` and then the world
    moves: new blocking lint codes land (llm-attribution 2026-08-24, the
    review-source arm 2026-08-27), or the hub picks up a live
    ``contradicts`` edge — and nothing re-gates the staged row, so the
    ``/nanopub`` queue keeps offering dead work. The 2026-08-27 audit found
    13 of 135 staged rows already unmintable.

    Deliberately narrower than ``run_mint_gates``: only the sentence lints
    (code-drift-sensitive) and the contradicts edge (world-drift-sensitive)
    are re-checked. The payload gates (quote/snip/containment) have nothing
    to bite on — a candidate carries no grounding envelope yet — and the
    structural arms barely move under a code release.

    The row's hub must also still *be* a strict claim hub — live
    ``TAPROOT:claim`` **and** ``STATUS:canonical`` (the tag literals are
    inlined, not imported; see :func:`_check_claim_hub_dedup_index`). A row
    failing that reports ``noncanonical`` regardless of lint: the
    2026-08-27 review found 3 staged rows carrying ``TAPROOT:claim`` alone
    — chase-tree findings, never hubs. The remedy is routing them back to
    the finding lifecycle; this check only surfaces them.
    """
    sql = """
        SELECT r.ref_id, r.title, p.artifact_type,
               EXISTS (
                   SELECT 1 FROM links l
                    JOIN refs pr ON pr.ref_id = l.src_ref_id
                                AND pr.retired_at IS NULL
                   WHERE l.dst_ref_id = r.ref_id AND l.relation = 'contradicts'
               ) AS disputed,
               (EXISTS (
                    SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = r.ref_id
                       AND (rt.expires_at IS NULL OR rt.expires_at > now())
                       AND t.namespace = 'TAPROOT' AND t.value = 'claim'
                )
                AND EXISTS (
                    SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
                     WHERE rt.ref_id = r.ref_id
                       AND (rt.expires_at IS NULL OR rt.expires_at > now())
                       AND t.namespace = 'STATUS' AND t.value = 'canonical'
                )) AS canonical
          FROM nanopub_publish p
          JOIN refs r ON r.ref_id = p.claim_ref_id AND r.retired_at IS NULL
         WHERE p.state = 'candidate'
         ORDER BY p.id
    """
    try:
        rows = conn.execute(sql).fetchall()
    except Exception:
        log.exception("health_digest: nanopub-candidates probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception(
                "health_digest: rollback after nanopub-candidates probe failed"
            )
        return CheckResult(
            "nanopub",
            "staged_candidates_fresh",
            "unknown",
            "staged nanopub candidates: probe failed",
            _WARN,
        )
    if not rows:
        return CheckResult(
            "nanopub",
            "staged_candidates_fresh",
            "ok",
            "staged nanopub candidates: none staged",
            _WARN,
        )
    stale: list[str] = []
    for ref_id, title, artifact_type, disputed, canonical in rows:
        reason = candidate_stale_reason(
            canonical=bool(canonical),
            disputed=bool(disputed),
            title=str(title or ""),
            artifact_type=str(artifact_type),
        )
        if reason is not None:
            stale.append(f"fi{int(ref_id)}({reason.label})")
    if not stale:
        return CheckResult(
            "nanopub",
            "staged_candidates_fresh",
            "ok",
            f"staged nanopub candidates: {len(rows)}/{len(rows)} pass "
            "current mint gates",
            _WARN,
        )
    shown = "; ".join(stale[:4]) + ("; …" if len(stale) > 4 else "")
    return CheckResult(
        "nanopub",
        "staged_candidates_fresh",
        "stale",
        f"staged nanopub candidates: {len(stale)} of {len(rows)} staged "
        f"rows no longer pass the current mint gates — the /nanopub queue "
        f"is offering dead work ({shown})",
        _WARN,
    )


def _check_lanes_idle_beside_queue(conn: Any) -> CheckResult:
    """A job executor has old queued work but claimed nothing for an hour.

    Reads :func:`precis.health_checks.idle_lanes` (``claude_inproc`` is
    excluded there; nursery's dispatch-stall detector owns that lane)."""
    try:
        lanes = health_checks.idle_lanes(conn)
    except Exception:
        log.exception("health_digest: lanes_idle_beside_queue probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after lanes_idle probe failed")
        return CheckResult(
            "autonomy",
            "lanes_idle_beside_queue",
            "unknown",
            "job lanes: probe failed",
            _WARN,
        )
    if not lanes:
        return CheckResult(
            "autonomy",
            "lanes_idle_beside_queue",
            "ok",
            "job lanes: no executor idle beside queued work",
            _WARN,
        )
    detail = "; ".join(
        f"{lane.executor}: {lane.queued} queued behind a paused parent, "
        f"oldest {lane.oldest_queued_minutes}m"
        if lane.all_paused
        else f"{lane.executor}: {lane.queued} queued, "
        f"oldest {lane.oldest_queued_minutes}m, no claim in 1h"
        for lane in lanes
    )
    return CheckResult("autonomy", "lanes_idle_beside_queue", "stale", detail, _WARN)


def _check_agent_jobs_completing(conn: Any) -> CheckResult:
    """Agent (``claude_inproc``) jobs completing, not all-failing, in 6h.

    Idle-aware: zero completions in the window (nothing minted/ran) is
    ``ok`` — a quiet planner is not a broken one. Only "activity happened
    but every single completion failed" is stale."""

    try:
        row = _agent_completion_counts(conn)
        ok_n, failed_n = int(row[0] or 0), int(row[1] or 0)
    except Exception:
        log.exception("health_digest: agent_jobs_completing probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after agent_jobs probe failed")
        return CheckResult(
            "autonomy",
            "agent_jobs_completing",
            "unknown",
            "agent jobs: probe failed",
            _WARN,
        )
    if ok_n == 0 and failed_n == 0:
        return CheckResult(
            "autonomy",
            "agent_jobs_completing",
            "ok",
            "agent jobs: none completed in 6h (idle)",
            _WARN,
        )
    if failed_n > 0 and ok_n == 0:
        return CheckResult(
            "autonomy",
            "agent_jobs_completing",
            "stale",
            f"agent jobs: {failed_n} completed in 6h — ALL failing, zero successes",
            _WARN,
        )
    return CheckResult(
        "autonomy",
        "agent_jobs_completing",
        "ok",
        f"agent jobs: {ok_n} ok / {failed_n} failed in 6h",
        _WARN,
    )


#: Digest-line mirror of nursery's ``host-dark`` critical (5min narrower
#: window there; this is the softer, non-paging summary of the same fact —
#: nursery already pages, this just keeps it visible in the daily digest).
_HOSTS_ALIVE_SILENCE_MIN = 15
_HOSTS_ALIVE_LOOKBACK_DAYS = 30


def _check_hosts_alive(conn: Any) -> CheckResult:
    # Excludes ephemeral job-container identities (gr333066), mirroring
    # nursery._detect_host_dark's two-layer guard (gr306275 + gr331348): the
    # cooperative `meta.ephemeral` stamp, plus a non-cooperative belt on the
    # identity *shape* itself (a 12-hex host is a Docker container ID
    # regardless of who wrote it). The regex is inlined rather than shared
    # from `heartbeat._CONTAINER_ID_RE` — this check must not depend on the
    # module it watches, same rationale as nursery's copy.
    sql = """
        SELECT hh.host, hh.ts
          FROM host_heartbeat hh
         WHERE hh.ts < now() - (%(silence)s || ' minutes')::interval
           AND (hh.meta->>'ephemeral') IS DISTINCT FROM 'true'
           AND hh.host !~ '^[0-9a-f]{12}$'
           -- A one-off dev checkout (gr625282): it reported a worker_units
           -- snapshot that is empty or probed-and-found-zero-units, and has
           -- never recorded worker activity, so it is not a fleet member.
           -- A row with no snapshot key stays eligible.
           AND NOT (
               hh.meta ? 'worker_units'
               AND (
                   hh.meta->'worker_units' = '{}'::jsonb
                   OR hh.meta->'worker_units'->'units' = '{}'::jsonb
               )
               AND COALESCE(hh.meta->'activity', '{}'::jsonb) = '{}'::jsonb
           )
           AND EXISTS (
               SELECT 1 FROM worker_logs wl
                WHERE wl.host = hh.host
                  AND wl.ts > now() - (%(lookback)s || ' days')::interval
           )
         ORDER BY hh.ts ASC
         LIMIT 50
    """
    try:
        rows = conn.execute(
            sql,
            {
                "silence": _HOSTS_ALIVE_SILENCE_MIN,
                "lookback": _HOSTS_ALIVE_LOOKBACK_DAYS,
            },
        ).fetchall()
    except Exception:
        log.exception("health_digest: hosts_alive probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after hosts_alive probe failed")
        return CheckResult(
            "infra", "hosts_alive", "unknown", "hosts alive: probe failed", _WARN
        )
    if not rows:
        return CheckResult(
            "infra", "hosts_alive", "ok", "hosts alive: all fresh", _WARN
        )
    names = ", ".join(str(r[0]) for r in rows)
    return CheckResult(
        "infra",
        "hosts_alive",
        "stale",
        f"hosts alive: {names} dark >{_HOSTS_ALIVE_SILENCE_MIN}min "
        "per heartbeat (see nursery's host-dark alert if one is open)",
        _WARN,
    )


def _check_alert_backlog_rot(conn: Any) -> CheckResult:
    """Untracked, unacked open alerts nobody has closed in a week — "the
    response loop is rotting".

    Rot is *unowned* age, not raw age (gr805156): most of a big backlog's
    named age is already in someone's queue — tracked by a live gripe,
    acked by an operator, or held open by design — and counting it reads
    as a growing P0-shaped number while the genuinely neglected slice
    stays invisible. So this check subtracts three owned-by-definition
    slices from the age-based backlog, all read live:

    * ``watchdog:meta`` — this check's own alert source. Once it fires,
      its alert ages past seven days and then counts itself, so the
      condition can never clear no matter what an operator does:
      ``al187588`` sat open from 2026-08-02 with ``seen_count`` 1053 for
      exactly that reason. A watchdog must not be its own subject.
    * Acked alerts (:data:`~precis.alerts.ACKED_SQL`) — an ack is an
      operator saying "seen, handling on my clock".
    * Alerts bound to a live (non-terminal) gripe — the same
      :func:`_tracked_alert_ids` binding the nursery-backlog aggregate
      uses — or by a live router gripe's ``watchdog-condition:`` body
      marker (:func:`_open_marker_gripes_on`; the router writes no link,
      and the source-wide ``source/backlog`` (nursery backlogs) or
      ``source/all`` (aggregate-mode tracked sources such as
      ``quest_tick``) marker covers every alert of its source) — and alerts whose registered rule is a by-design hold
      (:data:`~precis.alert_ids.HOLD_RULE_IDS`: one-shot historical
      notices like ``plan_dispatch/plan-moot``, alerts kept open for a
      human review like ``nursery:stale-halt``).

    Only what survives all three exclusions is rot.
    """
    sql = f"""
        SELECT r.ref_id,
               COALESCE(r.alert_source, r.meta->>'alert_source') AS source,
               COALESCE(r.fingerprint, r.meta->>'fingerprint') AS fingerprint,
               r.meta->>'rule_id' AS rule_id
          FROM refs r
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'alert' AND r.retired_at IS NULL
           AND t.namespace = 'OPEN' AND t.value = %s
           AND r.created_at < now() - interval '7 days'
           AND coalesce(r.meta->>'alert_source', '') <> 'watchdog:meta'
           AND NOT {ACKED_SQL}
    """
    try:
        rows = conn.execute(sql, (STATE_OPEN,)).fetchall()
        tracked = _tracked_among(conn, [int(r[0]) for r in rows])
        markers = set(_open_marker_gripes_on(conn))
    except Exception:
        log.exception("health_digest: alert_backlog_rot probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception(
                "health_digest: rollback after alert_backlog_rot probe failed"
            )
        return CheckResult(
            "meta", "alert_backlog_rot", "unknown", "alert backlog: probe failed", _INFO
        )
    rot = 0
    held = 0
    marked = 0
    for ref_id, source, fingerprint, rule in rows:
        if int(ref_id) in tracked:
            continue
        # The router's own gripes bind by body marker, not by a link: the
        # per-alert ``source/fingerprint`` one, or a source-wide aggregate
        # the router files per source (same source-mode rules as
        # ``_route_findings``): ``source/backlog`` for the capped nursery
        # backlogs, ``source/all`` for aggregate-mode tracked sources.
        src = str(source)
        if (
            (src, str(fingerprint)) in markers
            or (
                src in _NURSERY_BACKLOG_SOURCES
                and (src, _NURSERY_BACKLOG_FP) in markers
            )
            or (
                _TRACKED_SOURCES.get(src, (0.0, ""))[1] == "aggregate"
                and (src, _TRACKED_AGG_FP) in markers
            )
        ):
            marked += 1
            continue
        # Alerts minted before ``meta.rule_id`` stamping resolve from the
        # registry the same way ``raise_alert`` stamps it.
        rule = rule or alert_ids.rule_id(str(source), str(fingerprint))
        if rule in alert_ids.HOLD_RULE_IDS:
            held += 1
            continue
        rot += 1
    if rot == 0:
        note = ""
        if tracked or marked or held:
            note = (
                f" ({len(tracked) + marked} tracked by a live gripe, "
                f"{held} on a by-design hold)"
            )
        return CheckResult(
            "meta",
            "alert_backlog_rot",
            "ok",
            f"alert backlog: no untracked, unacked open alert(s) >7d{note}",
            _INFO,
        )
    return CheckResult(
        "meta",
        "alert_backlog_rot",
        "stale",
        f"alert backlog: {rot} untracked, unacked open alert(s) older "
        "than 7 days — the response loop is rotting",
        _INFO,
    )


#: Trailing window the ``tool_latency_regressed`` check compares the last
#: hour against. The DB keeps no deploy timestamp, so "since the last
#: deploy" (gr479849) reads as "against the week before this hour"; a
#: deploy that slows a pair shows the same doubling.
_TOOL_LATENCY_BASELINE_S = 7 * 86400

#: Minimum calls each window needs before ``tool_latency_regressed``
#: judges a pair — deliberately separate from
#: :data:`~precis.health_checks.TOOL_LATENCY_MIN_CALLS`, which gates the
#: budget check. The week-long baseline wants the larger sample: a
#: sparse baseline's p95 is a few calls' luck, and put/fleet's n=10
#: ~0 ms week read one 6 s hour as "more than doubled" — the alert
#: flapped open 24x on that noise (gr542156). The hour floor matches
#: the budget check's: under 10 calls the p95 interpolates toward the
#: max, so two slow calls in a 6-call hour cleared the second-slowest
#: guard and flapped the alert a third time (gr798548).
_TOOL_LATENCY_REGRESSION_MIN_CALLS = 10
_TOOL_LATENCY_REGRESSION_MIN_BASELINE_CALLS = 30

#: Absolute margin over the baseline p95 a regression must clear on top
#: of the 2x ratio — see :func:`_regression_line_ms`. A pair whose p95
#: doubled but stayed within this of the baseline is not reported:
#: 40 ms → 90 ms is noise, not a slow MCP, and under a ~1 s baseline
#: this margin is the only term with teeth.
_TOOL_LATENCY_REGRESSION_FLOOR_MS = 1000


def _regression_line_ms(baseline_p95_ms: int) -> int:
    """The effective "doubled" line a pair's p95 (and second-slowest
    call) must clear to count as regressed: the larger of twice the
    baseline and the baseline plus the absolute floor. Below a ~1 s
    baseline the ratio term collapses toward zero — twice ~0 is ~0 — so
    the margin carries the floor and a near-zero week cannot make a
    merely slowish hour read as a regression (gr542156)."""
    return max(2 * baseline_p95_ms, baseline_p95_ms + _TOOL_LATENCY_REGRESSION_FLOOR_MS)


def _fmt_pair(t: health_checks.ToolLatency, *, with_baseline: bool = False) -> str:
    s = f"{t.verb}/{t.kind} p95 {t.p95_ms / 1000:.1f}s"
    if with_baseline and t.baseline_p95_ms is not None:
        return f"{s} (week {t.baseline_p95_ms / 1000:.1f}s, n={t.calls})"
    return f"{s} > {t.budget_ms / 1000:.0f}s budget (n={t.calls})"


def _two_over(t: health_checks.ToolLatency, line_ms: int) -> bool:
    """p95 and the second-slowest call both over ``line_ms``."""
    s2 = t.second_slowest_ms
    return t.p95_ms > line_ms and s2 is not None and s2 > line_ms


def _tool_latency_checks(conn: Any) -> list[CheckResult]:
    """MCP tool-call latency over the last hour from the ``tool_calls``
    ledger (gr479849): ``tool_latency`` goes stale when a verb/kind's p95
    exceeds its budget
    (:func:`precis.health_checks.tool_latency_budget_ms`);
    ``tool_latency_regressed`` when it cleared
    :func:`_regression_line_ms` — the doubled baseline or baseline +
    the absolute floor, whichever is higher — against a
    ``_TOOL_LATENCY_REGRESSION_MIN_BASELINE_CALLS``-call trailing week
    (gr542156). Budget pairs under
    :data:`~precis.health_checks.TOOL_LATENCY_MIN_CALLS` calls are not
    judged, and a pair needs its second-slowest call over the line too:
    one cold call after a restart is not a slow MCP. The hour's median
    must also clear the absolute floor on top of the week's p95 — two
    stragglers in a heavy-tailed pair are not a regression (gr646231),
    and against a near-zero baseline an unfloored median bar is no bar
    at all (gr798548).

    The budget finding fans out **one row per breaching pair**,
    fingerprinted ``tool_latency/<verb>/<kind>`` (registered as
    ``watchdog:infra/tool_latency/{pair}``): each pairing gets its own
    alert and router-filed tracker gripe, which auto-closes when that
    pair returns under budget. One aggregate alert mixed the pairings —
    its body named only whatever breached this hour, so a rotating
    chronic flap (search/paper gr714018, put/finding + search/taxon
    gr728789) could never accumulate a per-pairing history and every
    new pairing read as "not covered by the existing tracker".

    The tracker is gated on persistence, not just the breach: the router
    files it only after the pair's alert has stayed open past the
    group's self-heal budget (``infra`` → 24h at warn,
    :func:`_route_findings`), and the alert resolves — resetting that
    clock — the moment the pair returns under budget. An intermittent
    flap that never holds one 24h stretch therefore files no tracker;
    its per-pairing history lives in the alert log under the stable
    fingerprint (each stretch its own ``tool_latency/<verb>/<kind>``
    alert row) until one breach runs long enough.
    """
    try:
        rows = health_checks.tool_latency(conn, baseline_s=_TOOL_LATENCY_BASELINE_S)
    except Exception:
        log.exception("health_digest: tool_latency probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after tool_latency probe failed")
        return [
            CheckResult(
                "infra", "tool_latency", "unknown", "tool latency: probe failed", _WARN
            ),
            CheckResult(
                "infra",
                "tool_latency_regressed",
                "unknown",
                "tool latency trend: probe failed",
                _INFO,
            ),
        ]
    floor = health_checks.TOOL_LATENCY_MIN_CALLS
    judged = [t for t in rows if t.calls >= floor]
    over = [t for t in judged if _two_over(t, t.budget_ms)]
    regressed = [
        t
        for t in rows
        if t.calls >= _TOOL_LATENCY_REGRESSION_MIN_CALLS
        and t.baseline_calls >= _TOOL_LATENCY_REGRESSION_MIN_BASELINE_CALLS
        and t.baseline_p95_ms is not None
        and _two_over(t, _regression_line_ms(t.baseline_p95_ms))
        # A shifted pair moves its typical call, not just its tail: at
        # n~20 the p95 is the 2nd-slowest call, so two stragglers in a
        # heavy-tailed pair (get/job, gr646231) cleared every other bar.
        # The bar carries the absolute floor too — against a near-zero
        # baseline "over the week's p95" is no bar, and a fast pair's
        # noisy tail flapped on it a third time (gr798548).
        and t.p50_ms > max(t.baseline_p95_ms, _TOOL_LATENCY_REGRESSION_FLOOR_MS)
    ]

    # The finding's NAME stays the fixed check name (the pinned-id contract:
    # a rename is a reviewed change); the pairing identity lives in the
    # fingerprint, which is what alerts, tracker gripes and /health rows
    # address. The detail carries the call-log localization gr728789 asks
    # for: per-serving-endpoint p95 (slow on one endpoint → that serving
    # process/host; slow on every endpoint → the pair's own path or a
    # shared resource), the p95 of OTHER pairs' calls that overlapped its
    # over-budget calls (concurrent traffic slow → the wait sat in a
    # shared resource; fast → the pair's own handler path — the
    # handler-vs-shared split a per-endpoint p95 alone can't give), and
    # how many other pairs breached the same hour.
    def _pair_detail(t: health_checks.ToolLatency) -> str:
        detail = "tool latency 1h: " + _fmt_pair(t)
        try:
            # Savepoint (the same guard _freshness_layer1's budget lookups
            # carry): a failed breakdown query must not abort the shared
            # connection the remaining Layer-1 checks run on — without it
            # the exception is caught but the transaction stays aborted
            # and every later check on this conn reports "probe failed".
            with conn.transaction():
                eps = health_checks.tool_latency_by_endpoint(conn, t.verb, t.kind)
                overlap = health_checks.tool_latency_overlap(
                    conn, t.verb, t.kind, line_ms=t.budget_ms
                )
        except Exception:
            log.exception(
                "health_digest: tool_latency endpoint breakdown failed for %s/%s",
                t.verb,
                t.kind,
            )
        else:
            if eps:
                detail += " — by endpoint: " + ", ".join(
                    f"{e.label} p95 {e.p95_ms / 1000:.1f}s n={e.calls}" for e in eps
                )
            if overlap is not None:
                detail += (
                    f"; concurrent others p95 {overlap.p95_ms / 1000:.1f}s "
                    f"n={overlap.calls}"
                )
        if len(over) > 1:
            detail += f"; {len(over) - 1} other pair(s) also over"
        return detail

    budget: list[CheckResult] = [
        CheckResult(
            "infra",
            "tool_latency",
            "stale",
            _pair_detail(t),
            _WARN,
            fingerprint=f"tool_latency/{t.verb}/{t.kind}",
        )
        for t in over
    ]
    if not budget:
        budget.append(
            CheckResult(
                "infra",
                "tool_latency",
                "ok",
                f"tool latency 1h: {len(judged)} verb/kind pair(s) within budget",
                _WARN,
            )
        )
    trend = (
        CheckResult(
            "infra",
            "tool_latency_regressed",
            "stale",
            "tool latency 1h more than doubled: "
            + "; ".join(_fmt_pair(t, with_baseline=True) for t in regressed),
            _INFO,
        )
        if regressed
        else CheckResult(
            "infra",
            "tool_latency_regressed",
            "ok",
            "tool latency 1h: no pair doubled against the past week",
            _INFO,
        )
    )
    return [*budget, trend]


def _endpoint_dark_check(conn: Any) -> CheckResult:
    """Report recent MCP client traffic gaps while other callers stayed active."""
    try:
        dark = health_checks.endpoint_dark(conn)
    except Exception:
        log.exception("health_digest: endpoint_dark probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after endpoint_dark failed")
        return CheckResult(
            "infra", "endpoint_dark", "unknown", "endpoint dark: probe failed", _WARN
        )
    if dark:
        return CheckResult(
            "infra",
            "endpoint_dark",
            "stale",
            "MCP client(s) had a traffic gap of at least "
            f"{health_checks.ENDPOINT_DARK_WINDOW_S // 60} min while other calls "
            "continued: " + ", ".join(dark),
            _WARN,
        )
    return CheckResult(
        "infra", "endpoint_dark", "ok", "endpoint dark: no client went silent", _WARN
    )


#: Window the ``frozen_write`` check reads ``worker_logs`` over: two hourly
#: digest runs, so one refused write is seen by the next run whatever its
#: phase, and the alert resolves two hours after the last one.
_FROZEN_WRITE_WINDOW_H = 2

_FROZEN_WRITE_SQL = """
SELECT table_name, logger, count(*), max(ts), array_agg(DISTINCT host)
  FROM (
    SELECT substring(
               coalesce(payload->>'error_msg', '') || ' ' || message
               FROM 'permission denied for table ([A-Za-z0-9_.]+)'
           ) AS table_name,
           coalesce(logger, '-') AS logger, ts, host
      FROM worker_logs
     WHERE ts > now() - make_interval(hours => %s)
       AND level IN ('WARNING', 'ERROR', 'CRITICAL')
       AND (message LIKE '%%permission denied for table%%'
            OR payload->>'error_msg' LIKE '%%permission denied for table%%')
  ) refused
 WHERE table_name IS NOT NULL
 GROUP BY table_name, logger
 ORDER BY table_name, logger
"""


def _frozen_write_checks(conn: Any) -> list[CheckResult]:
    """A write the database refused, one finding per table and logger.

    After the copy the old content tables keep SELECT only, so a path still
    writing them fails with ``permission denied for table <t>``; the caller
    usually swallows it into a log line (gr8888550: once a minute for three
    days). Any such line in ``worker_logs`` raises on the next eval.
    """
    try:
        rows = conn.execute(_FROZEN_WRITE_SQL, (_FROZEN_WRITE_WINDOW_H,)).fetchall()
    except Exception:
        log.exception("health_digest: frozen_write probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after frozen_write failed")
        return [
            CheckResult(
                "infra", "frozen_write", "unknown", "frozen write: probe failed", _WARN
            )
        ]
    found = [
        CheckResult(
            "infra",
            "frozen_write",
            "stale",
            f"{count} write(s) to table {table} refused (permission denied) from "
            f"logger {logger} in {_FROZEN_WRITE_WINDOW_H}h, last "
            f"{last.astimezone(UTC).strftime('%Y-%m-%d %H:%M')} UTC, hosts "
            f"{', '.join(sorted(map(str, hosts)))}. On a copied "
            "database the old content tables are frozen: route the writer "
            "through core, do not grant.",
            _WARN,
            fingerprint=f"frozen_write/{table}/{logger}",
        )
        for table, logger, count, last, hosts in rows
    ]
    return found or [
        CheckResult(
            "infra",
            "frozen_write",
            "ok",
            f"frozen write: no refused write in {_FROZEN_WRITE_WINDOW_H}h",
            _WARN,
        )
    ]


#: The registry service name gating the role3 classifier (see
#: ``workers/registry.py``'s ``classify`` :class:`ServiceSpec`) — the name
#: :func:`_classify_gate_enabled` looks up.
_CLASSIFY_SERVICE_NAME = "classify"


def _classify_gate_enabled(store: Store) -> bool:
    """Does ``classify`` resolve enabled on at least one host right now?

    Reuses :func:`_resolve_enabled_somewhere` — the exact registry ×
    ``service_config`` predicate :func:`_layer2_checks` already uses for
    this same spec — rather than a second, possibly-drifting config read
    (gr204385's ask). Best-effort: a missing spec (registry edit gone
    wrong) or a ``service_config`` read failure (handled inside the
    helper, which logs and falls back to structural default) both read as
    "not enabled", matching ``classify``'s own default-OFF posture rather
    than risking a false "on".
    """
    spec = next((s for s in SERVICES if s.name == _CLASSIFY_SERVICE_NAME), None)
    if spec is None:
        return False
    return _resolve_enabled_somewhere(store, [spec]).get(_CLASSIFY_SERVICE_NAME, False)


def _idle_classify_check() -> CheckResult:
    """The ``chunks_classified`` reading when :func:`_classify_gate_enabled`
    is False — ``status="ok"`` (a non-finding, per :attr:`CheckResult.is_finding`)
    so a fleet where ``classify`` has simply never been turned on can never
    alert, mirroring the idle-aware backlog checks' own "empty backlog is
    healthy" non-finding shape rather than inventing a parallel status."""
    return CheckResult(
        "discovery",
        "chunks_classified",
        "ok",
        "a chunk classified (role3): classify is disabled by service_config "
        "(default-off) — idle by design, not stale",
        _WARN,
    )


#: Mirrors ``classify.py``'s ``ARTIFACT`` (``f"classify:cascade-v{CLASSIFY_VERSION}"``,
#: ``CLASSIFY_VERSION="1"``) and ``_CLAIM_COOLDOWN_MIN`` — kept as literals
#: here rather than imported, per this module's don't-depend-on-what-it-
#: watches convention (see the ``chunks_classified`` tuple's comment
#: above). A ``classify.py`` version bump must update
#: :data:`_CLASSIFY_ARTIFACT` too, or this probe under-counts the pending
#: pool after the bump (a stale artifact string never matches the new
#: claims, so every chunk looks perpetually unclaimed — still correct for
#: "is anything pending", just imprecise about the cooldown).
_CLASSIFY_ARTIFACT = "classify:cascade-v1"
_CLASSIFY_RECLAIM_COOLDOWN_MIN = 20


def _classify_pool_empty(conn: Any) -> bool:
    """True when no chunk is currently eligible for the classify cascade's
    claim — mirrors ``classify.py``'s ``_claim_slice``/``_reclaim_slice``
    predicate INLINE (this module deliberately does not import from what
    it watches, see the ``chunks_classified`` tuple's comment above).

    A chunk is pending iff it's an unretired paper's body ``paragraph``
    chunk over 120 chars with no ``ROLE3`` tag yet, AND either never
    claimed under :data:`_CLASSIFY_ARTIFACT` or claimed more than
    :data:`_CLASSIFY_RECLAIM_COOLDOWN_MIN` minutes ago — a poison chunk
    (gr331492) cycling under a fresh claim still counts as pending, so a
    hijacked chunk mid-retry never makes the pool read empty. ``EXISTS ...
    LIMIT 1`` shape, cheap even against the 1.3M-row corpus — only called
    when the ``chunks_classified`` marker is already over budget (see
    :func:`_layer1_checks`), never on the healthy path.
    """
    row = conn.execute(
        """
        SELECT NOT EXISTS (
            SELECT 1
              FROM chunks c JOIN refs r ON r.ref_id = c.ref_id
             WHERE r.kind = 'paper' AND r.retired_at IS NULL
               AND c.ord >= 0 AND c.chunk_kind = 'paragraph' AND length(c.text) > 120
               AND NOT EXISTS (
                     SELECT 1 FROM chunk_tags ct JOIN tags t ON t.tag_id = ct.tag_id
                      WHERE ct.chunk_id = c.chunk_id AND t.namespace = 'ROLE3'
                   )
               AND NOT EXISTS (
                     SELECT 1 FROM chunk_claims cl
                      WHERE cl.chunk_id = c.chunk_id AND cl.artifact = %(art)s
                        AND cl.claimed_at >= now() - (%(cooldown)s * interval '1 minute')
                   )
             LIMIT 1
        )
        """,
        {"art": _CLASSIFY_ARTIFACT, "cooldown": _CLASSIFY_RECLAIM_COOLDOWN_MIN},
    ).fetchone()
    # A missing row should never happen for `SELECT NOT EXISTS(...)`; fail
    # conservatively toward "not empty" so a probe hiccup can never silence
    # a genuinely stuck backlog.
    return bool(row[0]) if row else False


def _idle_classify_pool_empty_check() -> CheckResult:
    """The ``chunks_classified`` reading when the classify gate IS enabled
    but :func:`_classify_pool_empty` finds nothing left to claim —
    ``status="ok"`` (non-finding), same idle-by-design shape as
    :func:`_idle_classify_check`. gr331492: the classify backfill reached
    fresh-eligible=0 / reclaimable=0 in prod, so the ``ROLE3`` marker
    legitimately goes stale once the backlog drains — without this, the
    router re-files the same pipeline-stuck gripe forever against a pass
    that has simply finished its work."""
    return CheckResult(
        "discovery",
        "chunks_classified",
        "ok",
        "a chunk classified (role3): backlog drained — idle by design, not stale",
        _WARN,
    )


def _check_doctor_report_fresh(conn: Any) -> CheckResult:
    """The doctor is still filing reports.

    Every other consumer of the report treats its absence as a reason to
    fall back QUIETLY — this module's own push-body selector drops to the
    template (:func:`_select_push_body`) and ``briefing_cast`` drops its
    health line — so a doctor that stops reporting is invisible by
    construction. That is how the 2026-09-10 agent-host OAuth expiry ran two
    days with no report and no signal. This is the one check that reads the
    absence as a fault rather than a fallback.

    Freshness follows the newest body CHUNK, not the ref's ``created_at``:
    a same-day re-tick appends a paragraph without touching the ref (same
    reason :func:`precis.workers.doctor_report.latest_report` uses
    ``_last_tick_evidence``). Budget is the report's own
    ``FRESH_WINDOW`` (12h) doubled — one whole missed 8h cadence window is
    a blip, two consecutive ones is a fault.
    """
    sql = """
        SELECT GREATEST(
                 r.created_at,
                 COALESCE(MAX(c.created_at), r.created_at)
               )
          FROM refs r
          LEFT JOIN chunks c
            ON c.ref_id = r.ref_id AND c.retired_at IS NULL AND c.ord >= 0
         WHERE r.kind = 'draft' AND r.retired_at IS NULL
           AND r.meta->>'author' = 'doctor'
         GROUP BY r.ref_id, r.created_at
         ORDER BY r.created_at DESC
         LIMIT 1
    """
    # Lazy import, matching _lookup_fresh_doctor_report below: doctor_report
    # is read at call time so the budget has ONE home (its FRESH_WINDOW)
    # rather than a second copy of the number here.
    from precis.workers.doctor_report import FRESH_WINDOW

    budget_hours = 2 * FRESH_WINDOW.total_seconds() / 3600.0
    try:
        row = conn.execute(sql).fetchone()
    except Exception:
        log.exception("health_digest: doctor_report_fresh probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after doctor_report probe failed")
        return CheckResult(
            "autonomy",
            "doctor_report_fresh",
            "unknown",
            "doctor report: probe failed",
            _WARN,
        )
    if row is None or row[0] is None:
        return CheckResult(
            "autonomy",
            "doctor_report_fresh",
            "stale",
            "doctor report: none has ever been filed",
            _WARN,
        )
    latest = row[0]
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=UTC)
    age_h = (datetime.now(UTC) - latest).total_seconds() / 3600.0
    if age_h > budget_hours:
        return CheckResult(
            "autonomy",
            "doctor_report_fresh",
            "stale",
            f"doctor report: last tick wrote {age_h:.1f}h ago "
            f"(budget {budget_hours:.0f}h) — the doctor is not reporting; "
            f"check doctor_tick job failures",
            _WARN,
            age_hours=age_h,
        )
    return CheckResult(
        "autonomy",
        "doctor_report_fresh",
        "ok",
        f"doctor report: last tick wrote {age_h:.1f}h ago",
        _WARN,
        age_hours=age_h,
    )


def _check_post_migration_steps(conn: Any) -> CheckResult:
    """Migrations whose out-of-transaction follow-up has not run, by name.

    The probe and the registry of finishing commands live in
    :mod:`precis.migration_postchecks` — the same source the
    ``precis post-migration-check`` assert runs after the deploy's migrate
    play (gr514955). Prod ran weeks without 0226's per-kind ANN indexes or
    its NOT VALID constraints validated (gr513663); this row is the
    always-on half of that net. A pending step is ``warn``: the schema
    works, degraded — nothing here pages.
    """
    try:
        items = migration_postchecks.pending_post_steps(conn)
    except Exception:
        log.exception("health_digest: post-migration probe failed")
        try:
            conn.rollback()
        except Exception:
            log.exception("health_digest: rollback after post-migration probe failed")
        return CheckResult(
            "deploy",
            "post_migration_steps",
            "unknown",
            "post-migration steps: probe failed",
            _WARN,
        )
    if not items:
        return CheckResult(
            "deploy",
            "post_migration_steps",
            "ok",
            "post-migration steps: none pending",
            _WARN,
        )
    named = "; ".join(f"{i.name} on {i.table} -> {i.fix}" for i in items[:8])
    more = f"; +{len(items) - 8} more" if len(items) > 8 else ""
    return CheckResult(
        "deploy",
        "post_migration_steps",
        "stale",
        f"post-migration steps pending: {named}{more}",
        _WARN,
    )


def _layer1_checks(store: Store) -> list[CheckResult]:
    """All curated Layer-1 outcome checks, one connection, best-effort."""
    with store.pool.connection() as conn:
        out = _freshness_layer1(conn)
        out.append(_check_chunks_extracted(conn))
        out.append(_check_taproot_edges(conn))
        out += _idle_aware_backlog_checks(conn, store.pool)
        out.append(_check_card_forge(conn))
        out.append(_check_claim_hub_dedup_index(conn))
        out.append(_check_nanopub_candidates_fresh(conn))
        out.append(_check_agent_jobs_completing(conn))
        out.append(_check_lanes_idle_beside_queue(conn))
        out.append(_check_doctor_report_fresh(conn))
        out.append(_check_hosts_alive(conn))
        out.append(_check_alert_backlog_rot(conn))
        out.append(_check_post_migration_steps(conn))
        out += _tool_latency_checks(conn)
        out.append(_endpoint_dark_check(conn))
        out += _frozen_write_checks(conn)
    if not _classify_gate_enabled(store):
        out = [
            _idle_classify_check() if c.name == "chunks_classified" else c for c in out
        ]
    elif any(c.name == "chunks_classified" and c.status != "ok" for c in out):
        # Only pay for the (heavier) eligible-pool probe once the marker is
        # already over budget — the healthy path never runs this query.
        with store.pool.connection() as conn:
            pool_empty = _classify_pool_empty(conn)
        if pool_empty:
            out = [
                _idle_classify_pool_empty_check()
                if c.name == "chunks_classified"
                else c
                for c in out
            ]
    return out


# ── derived: cadence staleness (scheduler_leases) ────────────────────────

#: gr194430 §D blind spot: a cadence gated by ``eligible`` (§A) never seeds
#: a ``scheduler_leases`` row when its eligibility is false on *every*
#: host — the gate short-circuits ``run_scheduler_pass`` before
#: ``claim_scheduler_lease`` (see ``workers/scheduler.py``'s docstring), so
#: the row-per-lease loop above never sees it at all. That's invisible by
#: omission, not by an overdue row, so it needs its own check below.
#: ``materialize`` is exempt: it carries no ``eligible``/``host_affinity``
#: gate (any live worker always attempts the claim), it's flag-gated
#: *inside* the run instead (``PRECIS_MATERIALIZE_EMBED``,
#: ``workers/materialize.py``) — its lease is always seeded regardless of
#: the flag, so it can never legitimately land here, and listing it
#: defensively documents that a future refactor adding a pre-claim gate to
#: it must not make this check false-positive.
_CADENCE_NEVER_SEEDED_EXEMPT = frozenset({"materialize"})


#: Floor on the cadence-staleness margin (seconds) — see
#: :func:`_cadence_staleness_checks` for the measured rotation lengths that
#: set it. A short-interval cadence is judged against this, not its own
#: interval.
_CADENCE_MARGIN_FLOOR_S = 900

#: ``graph_garden`` is driven by an operator-seeded recurring todo, not a
#: ``scheduler_leases`` cadence — the cadence mint was retired (the
#: recurring's per-tick ``spawned_for_tick`` idempotency and its
#: collision-skip on a still-open previous child are the run bound).
#: Its staleness watchdog is :func:`_check_graph_garden` below.
#:
#: How far behind a live recurring may fall before the check reads stale:
#: missed ticks counted by ``ticks_since`` over the recurring's own cron —
#: ``>= _GARDEN_MISSED_TICKS`` means more than one whole bucket skipped,
#: which already carries ~one bucket of slack.
_GARDEN_MISSED_TICKS = 2
#: Spawn-to-job grace: a ``schedule:spawn`` event whose child still hasn't
#: produced a ``graph_garden`` job after this long means the dispatch or
#: executor lane — not the schedule — is wedged.
_GARDEN_DISPATCH_MARGIN_S = 3600


def _garden_check(store: Store) -> CheckResult:
    """Staleness for the recurring-driven ``graph_garden`` job.

    The driving recurring is a ``kind='todo'`` carrying
    ``meta.job_type='graph_garden'`` plus a ``meta.schedule`` block — the
    job-mode automation shape (``precis-recurring-help``). Stale when:

    * the service is lit but no such recurring exists (the operator
      seed never landed or was deleted), or
    * an unpaused recurring is more than one tick behind —
      :func:`ticks_since` on the last ``ref_events(source='schedule',
      event='spawn')`` ts (the recurring's ``created_at`` before its
      first spawn) — the spawner stopped or the queue is wedged, or
    * spawn events keep landing but no ``graph_garden`` job follows
      within ``_GARDEN_DISPATCH_MARGIN_S`` — children are minted yet
      never reach a job, or
    * the newest ``graph_garden`` job carries ``STATUS:failed`` —
      gr503581's lease-vs-run gap kept: a ticking schedule proves the
      tick fired, not that the run finished.

    A dark ``service_config`` (or every matching recurring paused) reads
    ok — nothing is expected while the service is off.
    """
    from precis.graph.garden.service import graph_garden_enabled
    from precis.workers.schedule.parse import parse_schedule, ticks_since

    dark = CheckResult(
        "cadence",
        "graph_garden",
        "ok",
        "graph_garden: service dark (no service_config row) — "
        "the recurring is not expected to produce",
        _WARN,
    )
    if not graph_garden_enabled(store):
        return dark
    try:
        with store.pool.connection() as conn:
            recs = conn.execute(
                "SELECT r.ref_id, r.created_at, r.meta->'schedule', "
                "  (SELECT t.value FROM ref_tags rt JOIN tags t USING (tag_id) "
                "    WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' "
                "    LIMIT 1) AS status, "
                "  (SELECT max(e.ts) FROM ref_events e "
                "    WHERE e.ref_id = r.ref_id AND e.source = 'schedule' "
                "      AND e.event = 'spawn') AS last_spawn "
                "FROM refs r WHERE r.kind = 'todo' AND r.retired_at IS NULL "
                "  AND r.meta ? 'schedule' "
                "  AND r.meta->>'job_type' = 'graph_garden' "
                "ORDER BY r.ref_id",
            ).fetchall()
            job = _latest_garden_run(conn)
    except Exception:
        log.warning("health_digest: graph_garden check failed", exc_info=True)
        return CheckResult(
            "cadence",
            "graph_garden",
            "unknown",
            "graph_garden: staleness probe failed",
            _WARN,
        )

    live = [r for r in recs if r[3] != "paused"]
    if recs and not live:
        return CheckResult(
            "cadence",
            "graph_garden",
            "ok",
            "graph_garden: recurring paused — nothing expected",
            _WARN,
        )
    if not live:
        return CheckResult(
            "cadence",
            "graph_garden",
            "stale",
            "graph_garden: service lit but no recurring todo carries "
            "meta.job_type='graph_garden' — the schedule tick is not "
            "seeded (precis-recurring-help)",
            _WARN,
        )

    def _aware(ts: Any) -> datetime:
        return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)

    now = datetime.now(UTC)
    last_spawn: datetime | None = None
    for _rid, created_at, spec, _status, spawn in live:
        try:
            sched = parse_schedule(dict(spec or {}))
        except (TypeError, ValueError):
            return CheckResult(
                "cadence",
                "graph_garden",
                "stale",
                f"graph_garden: recurring {_rid} carries an unparseable "
                "meta.schedule — it can never tick",
                _WARN,
            )
        if sched.cron is None:
            continue  # a one-shot 'at' schedule has no missed-tick count
        spawn_at = _aware(spawn) if spawn is not None else None
        base = spawn_at if spawn_at is not None else _aware(created_at)
        missed = ticks_since(
            base,
            replace(sched, backfill_missed=True),
            now=now,
        )
        if len(missed) >= _GARDEN_MISSED_TICKS:
            return CheckResult(
                "cadence",
                "graph_garden",
                "stale",
                f"graph_garden: recurring {_rid} is {len(missed)} ticks "
                f"behind (last spawn "
                f"{spawn_at.isoformat() if spawn_at is not None else 'never'}) — "
                "the schedule spawner stopped or the queue is wedged",
                _WARN,
            )
        if spawn_at is not None and (last_spawn is None or spawn_at > last_spawn):
            last_spawn = spawn_at

    if last_spawn is not None:
        # The newest spawn owes a job once it is older than the dispatch
        # margin — a spawn inside the margin may still be in flight, and
        # a job created *before* it can't be its child.
        spawn_age = (now - last_spawn).total_seconds()
        job_ts = _aware(job[1]) if job is not None else None
        owes_a_job = job_ts is None or job_ts < last_spawn
        if spawn_age > _GARDEN_DISPATCH_MARGIN_S and owes_a_job:
            return CheckResult(
                "cadence",
                "graph_garden",
                "stale",
                "graph_garden: schedule spawning but no graph_garden job "
                f"within {_GARDEN_DISPATCH_MARGIN_S}s "
                f"(last spawn {last_spawn.isoformat()}, newest job "
                f"{job_ts.isoformat() if job_ts else 'none'}) — spawned "
                "children are not reaching the executor",
                _WARN,
            )
    if job is not None and job[2] == "failed":
        return CheckResult(
            "cadence",
            "graph_garden",
            "stale",
            "graph_garden: schedule on time but the newest graph_garden "
            f"job (ref {int(job[0])}) carries STATUS:failed — the tick "
            "fired, the run did not finish",
            _WARN,
        )
    return CheckResult(
        "cadence",
        "graph_garden",
        "ok",
        "graph_garden: recurring ticking on schedule",
        _WARN,
    )


def _service_off_cadences(store: Store) -> dict[str, str]:
    """``cadence name → service`` for ``service=``-gated cadences whose
    service resolves OFF on every host — gr567427's deliberate-off
    carve-out, the lease-clock analogue of pass-dead-on-host's
    ``prio = 0`` skip.

    ``run_scheduler_pass`` gates the claim on
    ``ServiceConfigResolver.enabled(service, default_on=False)`` — dark
    until a ``service_config`` row lights it, resolved per host with an
    exact-host row beating ``'*'``. Fleet-wide off is therefore "no row
    for the service carries ``prio > 0``": every exact-host row is 0 or
    absent AND the ``'*'`` row is 0 or absent, so no host's resolved
    prio clears the gate and the seeded lease going stale is expected,
    not a finding. Same ``service_config`` source of truth pass-dead
    reads; a read failure returns empty — fail toward alerting, never
    toward silence.
    """
    gated = {cad.name: cad.service for cad in CADENCES if cad.service is not None}
    if not gated:
        return {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT service, host, prio FROM service_config "
                "WHERE service = ANY(%s)",
                (sorted(set(gated.values())),),
            ).fetchall()
    except Exception:
        log.warning("health_digest: service_config read failed", exc_info=True)
        return {}
    lit = {str(service) for service, _host, prio in rows if int(prio) > 0}
    return {name: svc for name, svc in gated.items() if svc not in lit}


def _cadence_staleness_checks(store: Store) -> list[CheckResult]:
    """Every ``scheduler_leases`` row overdue past ``interval_s + margin``,
    plus (gr194430) every registry cadence with **no** lease row at all,
    plus :func:`_garden_check` for the recurring-driven ``graph_garden``
    job (no lease row — it's not a scheduler cadence). Lease rows whose
    name is no longer in :data:`CADENCES` are skipped — a retired
    cadence's residue can't be "stopped", it just can't fire. Cadences
    whose ``service`` gate is dark fleet-wide
    (:func:`_service_off_cadences`) are skipped the same way — a
    deliberate off state, not a stopped cadence (gr567427).

    Zero per-cadence config — a cadence added to ``workers/scheduler.py``
    is watched the moment it seeds its first lease row, no digest edit.
    ``margin = max(interval_s, _CADENCE_MARGIN_FLOOR_S)`` — generous enough
    that a normal rotation never trips it, tight enough that a
    genuinely-stopped cadence still trips within a fraction of the 6h
    self-heal budget its ``watchdog:cadence`` alert carries.

    Why the floor is 15 min and not the old 300 s: a cadence fires from
    the ``scheduler`` pass of whichever worker's rotation reaches it, and a
    rotation is as long as its slowest pass. Measured 2026-09-25 (12h,
    prod): the agent host's system worker cycles every ~34 min (``fetch_oa`` up
    to 43 min, ``fetch_google_patents`` 32 min, ``orcid_enrich`` 12 min,
    all by their own pacing), the second worker host's every ~7.5 min with 9 gaps over
    10 min in 6h. A 300 s cadence with a 300 s margin therefore read
    "stale" every time the second worker host's rotation ran long — ``materialize``
    flapped 5× in one morning while firing every 5–13 min, never stopped.
    The check's job is "stopped firing", a days-scale rot; 15 min of
    lateness is the worker architecture, not a finding.

    The never-seeded half closes §D's blind spot: an ``eligible`` gate
    (``dream_agent``/``anki_sync``/``structural``/``deep_review``) that's
    false on every host — e.g. its enabling env lost fleet-wide in a
    deploy-template regression — means the cadence never wins its first
    claim, so no ``scheduler_leases`` row ever exists for it to go stale.
    The lease-row loop above is blind to that by construction (it only
    iterates rows that exist); the absence itself, sustained past this
    eval, is the only signal available without reaching into remote hosts'
    env, so any :data:`CADENCES` entry outside
    :data:`_CADENCE_NEVER_SEEDED_EXEMPT` with no lease row at all is
    flagged — distinctly named (``<name>/never-seeded``) so it never
    collides with that same cadence's ordinary overdue-lease finding above.
    """
    out: list[CheckResult] = []
    try:
        leases = store.scheduler_leases()
    except Exception:
        log.exception("health_digest: scheduler_leases read failed")
        return [
            CheckResult(
                "cadence",
                "scheduler_leases",
                "unknown",
                "cadence staleness: read failed",
                _WARN,
            )
        ]
    off = _service_off_cadences(store)
    seeded = {lease.name for lease in leases}
    for cad in CADENCES:
        if (
            cad.name in seeded
            or cad.name in _CADENCE_NEVER_SEEDED_EXEMPT
            or cad.name in off
        ):
            continue
        out.append(
            CheckResult(
                "cadence",
                f"{cad.name}/never-seeded",
                "stale",
                f"{cad.name}: expected cadence has no scheduler_leases row "
                "on any host — its eligibility gate may be false fleet-wide "
                "(enabling env lost in a deploy-template regression), so it "
                "has never won its first claim",
                _WARN,
            )
        )
    now = datetime.now(UTC)
    registered = {cad.name for cad in CADENCES}
    for lease in leases:
        if lease.name not in registered:
            # A lease row for a cadence no longer in the registry is
            # residue, not a stopped cadence (e.g. graph_garden's
            # retired cadence mint — nothing can fire it anymore, so
            # "stopped firing" would flap forever).
            continue
        if lease.name in off:
            # Deliberately dark: the service gate resolves prio 0 on
            # every host, so no claim is expected and lease staleness is
            # the off state, not a fault (gr567427). The ok row keeps the
            # snapshot honest about why nothing is judged.
            out.append(
                CheckResult(
                    "cadence",
                    lease.name,
                    "ok",
                    f"{lease.name}: {off[lease.name]} dark in "
                    "service_config on every host — deliberately off, "
                    "lease staleness not expected",
                    _WARN,
                )
            )
            continue
        margin_s = max(lease.interval_s, _CADENCE_MARGIN_FLOOR_S)
        next_fire = lease.next_fire_at
        if next_fire.tzinfo is None:
            next_fire = next_fire.replace(tzinfo=UTC)
        overdue_s = (now - next_fire).total_seconds()
        if overdue_s <= margin_s:
            out.append(
                CheckResult(
                    "cadence",
                    lease.name,
                    "ok",
                    (
                        f"{lease.name}: on schedule (next due in {-overdue_s / 60:.0f}min)"
                        if overdue_s < 0
                        else f"{lease.name}: fired within interval+margin"
                    ),
                    _WARN,
                )
            )
            continue
        last_fired = (
            f"{_hours_since(lease.last_fired_at):.1f}h ago"
            if lease.last_fired_at
            else "never"
        )
        out.append(
            CheckResult(
                "cadence",
                lease.name,
                "stale",
                f"{lease.name}: stopped firing — overdue "
                f"{overdue_s / 60:.0f}min past interval+margin "
                f"({lease.interval_s}s + {margin_s}s), last fired {last_fired} "
                f"on {lease.last_host or 'unknown'}",
                _WARN,
            )
        )
    out.append(_garden_check(store))
    return out


# ── derived: Layer-2 registry × service_config × worker_logs coherence ──


def _resolve_enabled_somewhere(
    store: Store, specs: list[ServiceSpec]
) -> dict[str, bool]:
    """For each ``spec``, does it resolve enabled on at least one host?

    Mirrors :class:`precis.workers.service_config.ServiceConfigResolver`'s
    semantics (exact-host row beats the ``*`` wildcard, which beats the
    structural default) without needing a specific host in hand: an exact
    ``prio > 0`` row on ANY host means "enabled somewhere"; otherwise the
    ``*`` wildcard row (if any) decides; otherwise fall back to the
    structural default, which mirrors the live gate
    ``cli/worker.py::_profile_default_on`` — profile membership
    (``default_profiles`` non-empty and on this host's profile). §L retired
    ``enable_env`` as a default source: an ``enable_env``-only spec defaults
    OFF absent an explicit ``service_config`` row.

    Inbound chase registers by profile but requires positive priority
    and the live spend flag before the rotation expects activity.
    """
    structural = {
        s.name: bool(s.default_profiles) and s.name != "inbound_chase" for s in specs
    }
    if not structural:
        return {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT service, host, prio FROM service_config WHERE service = ANY(%s)",
                (list(structural),),
            ).fetchall()
    except Exception:
        log.warning("health_digest: service_config read failed", exc_info=True)
        rows = []
    by_service: dict[str, list[tuple[str, int]]] = {}
    for service, host, prio in rows:
        by_service.setdefault(str(service), []).append((str(host), int(prio)))

    out: dict[str, bool] = {}
    for name, default_on in structural.items():
        if name == "inbound_chase" and not inbound_chase_enabled(store=store):
            out[name] = False
            continue
        service_rows = by_service.get(name, [])
        if any(host != "*" and prio > 0 for host, prio in service_rows):
            out[name] = True
            continue
        wildcard = next((prio for host, prio in service_rows if host == "*"), None)
        out[name] = (wildcard > 0) if wildcard is not None else default_on
    return out


#: Flat Layer-2 activity window (hours) for rotation ref-passes —
#: ``run_loop`` logs a ``payload.handler`` row every cycle, so 24 h of
#: silence is real silence.
_LAYER2_WINDOW_H = 24.0

#: A cadence-fired pass writes its liveness row only per *fire*, so a
#: flat 24 h window flaps silent for ``interval − 24 h`` every cycle on
#: cadences slower than a day (``citer_watch`` fires every 24h57m and
#: alerted ~1 h/day once lit, gr551641). Its window is the flat floor or
#: this margin × the cadence's interval, whichever is larger.
_LAYER2_CADENCE_MARGIN = 1.5


def _layer2_window_hours(store: Store, specs: list[ServiceSpec]) -> dict[str, float]:
    """``spec.name → Layer-2 activity window (hours)`` for cadence-fired specs.

    Looked up from the scheduler's ``CADENCES`` registry by service name —
    not a hand-synced list, so a cadence's interval change moves the
    window with it. A spec no cadence fires keeps the flat
    :data:`_LAYER2_WINDOW_H`. A cadence's live ``resolve_interval`` wins
    when declared (``dream_agent``/``gripe_parked``), falling back to the
    static ``interval_s`` on a resolver fault.
    """
    cadences = {c.name: c for c in CADENCES}
    out: dict[str, float] = {}
    for spec in specs:
        cad = cadences.get(spec.name)
        if cad is None:
            continue
        interval_s = float(cad.interval_s)
        if cad.resolve_interval is not None:
            try:
                interval_s = float(cad.resolve_interval(store))
            except Exception:
                log.warning(
                    "health_digest: cadence interval resolution failed for %s",
                    cad.name,
                    exc_info=True,
                )
        out[spec.name] = max(
            _LAYER2_WINDOW_H, _LAYER2_CADENCE_MARGIN * interval_s / 3600.0
        )
    return out


def _layer2_checks(
    store: Store, *, specs: list[ServiceSpec] | None = None
) -> list[CheckResult]:
    """Registered PASS + ``ref_pass`` services that resolve enabled
    somewhere but show zero ``worker_logs`` activity in their window —
    24h for rotation passes, ``max(24h, 1.5 × cadence interval)`` for
    cadence-fired ones (:func:`_layer2_window_hours`).

    ``specs`` defaults to the real registry (``workers/registry.py``); a
    test passes a synthetic list to prove a newly-minted
    :class:`~precis.workers.registry.ServiceSpec` is picked up with zero
    edits to this module.
    """
    candidates = specs if specs is not None else list(all_services())
    pass_specs = [s for s in candidates if s.kind == ServiceKind.PASS and s.ref_pass]
    enabled = _resolve_enabled_somewhere(store, pass_specs)
    windows = _layer2_window_hours(store, pass_specs)
    # Name-scoped probe, not the console's unscoped rollup: the
    # ``= ANY(names)`` clause keeps the read indexable (a whole-table
    # ``pass IS NOT NULL`` clause seq-scans the full table — the gr557268
    # follow-up on the /factory 7-day window), and pass-keyed module
    # rows count toward liveness only for the names asked about.
    activity = health_checks.liveness_by_handler(
        store,
        [s.log_handler for s in pass_specs if enabled.get(s.name, False)],
        window_hours=max([_LAYER2_WINDOW_H, *windows.values()]),
    )

    out: list[CheckResult] = []
    for spec in pass_specs:
        if not enabled.get(spec.name, False):
            continue
        act = activity.get(spec.log_handler)
        # last_seen is UNFILTERED (any row attributable to the handler,
        # not just ok>0/failed>0 minted rows — a payload-free module line
        # counts via its `pass` key, gr557268): a healthy-idle pass logs
        # claimed=0 every cycle (workers/runner.py) and a zero-demand
        # cadence pass logs its own all-zero cycle line every fire,
        # neither with a last_ok nor a last_fail. Keying off those
        # alone misread "ran all day, nothing to do" as "never ran",
        # violating the idle-vs-stuck acceptance gate. The fetched window
        # is the widest any spec needs; each spec then measures the age
        # against its own window (a cadence-fired pass's covers its fire
        # spacing — :func:`_layer2_window_hours`).
        window_h = windows.get(spec.name, _LAYER2_WINDOW_H)
        age_h = _hours_since(act["last_seen"]) if act else None
        if age_h is not None and age_h <= window_h:
            continue  # has recent worker_logs activity — not silent
        out.append(
            CheckResult(
                "coherence",
                spec.name,
                "stale",
                f"{spec.name}: registered PASS resolves enabled but zero "
                f"worker_logs rows (ok or failed) in {window_h:g}h — "
                "intended-on but silent",
                _WARN,
            )
        )
    return out


def _evaluate_checks(
    store: Store, *, specs: list[ServiceSpec] | None = None
) -> list[CheckResult]:
    """Run every check from all three sources. Best-effort per source —
    one source's own defensive degrade-to-unknown never blocks another."""
    out: list[CheckResult] = []
    try:
        out += _layer1_checks(store)
    except Exception:
        log.exception("health_digest: layer-1 checks raised")
    try:
        out += _cadence_staleness_checks(store)
    except Exception:
        log.exception("health_digest: cadence-staleness checks raised")
    try:
        out += _layer2_checks(store, specs=specs)
    except Exception:
        log.exception("health_digest: layer-2 checks raised")
    return out


# ── findings → alerts ─────────────────────────────────────────────────

#: ``(group, check name) → alert fingerprint`` for every fixed-name check
#: this module emits. The fingerprint is the check's *failure id* (its
#: subject in :mod:`precis.alert_ids`), pinned here rather than derived
#: from ``CheckResult.name`` so renaming a check — a pure refactor — does
#: not mint a new id and silently auto-resolve the old one. Derived
#: checks (``cadence``, ``coherence``, ``condition``) are keyed by their
#: data (lease name, spec name, finding key) and fall through unchanged.
#: ``tests/test_alert_ids.py`` asserts every constant ``(group, name)``
#: pair in this module is listed here and resolves to a registered rule.
_PINNED_FINGERPRINTS: dict[tuple[str, str], str] = {
    ("ingest", "papers_ingested"): "papers_ingested",
    ("ingest", "news"): "news",
    ("ingest", "chunks_extracted"): "chunks_extracted",
    ("discovery", "chunks_classified"): "chunks_classified",
    ("discovery", "embed"): "embed",
    ("discovery", "chunk_keywords"): "chunk_keywords",
    ("reading", "morning_brief_cast"): "morning_brief_cast",
    ("reading", "cast_audio"): "cast_audio",
    ("reading", "card_forge"): "card_forge",
    ("knowledge", "taproot_edges"): "taproot_edges",
    ("taproot", "claim_hub_dedup_index"): "claim_hub_dedup_index",
    ("nanopub", "staged_candidates_fresh"): "staged_candidates_fresh",
    ("autonomy", "agent_jobs_completing"): "agent_jobs_completing",
    ("autonomy", "lanes_idle_beside_queue"): "lanes_idle_beside_queue",
    ("autonomy", "doctor_report_fresh"): "doctor_report_fresh",
    ("infra", "hosts_alive"): "hosts_alive",
    ("meta", "alert_backlog_rot"): "alert_backlog_rot",
    ("infra", "tool_latency"): "tool_latency",
    ("infra", "tool_latency_regressed"): "tool_latency_regressed",
    ("infra", "endpoint_dark"): "endpoint_dark",
    ("infra", "frozen_write"): "frozen_write",
    ("deploy", "post_migration_steps"): "post_migration_steps",
    # The graph gardener left the lease cadences for a recurring todo;
    # its watchdog keeps the id the derived lease check used to emit.
    ("cadence", "graph_garden"): "watchdog:cadence/graph_garden",
}


def check_fingerprint(check: CheckResult) -> str:
    """The alert fingerprint a check raises under — an explicit
    :attr:`CheckResult.fingerprint` (data-derived findings only) wins;
    otherwise the pin for a fixed-name check
    (:data:`_PINNED_FINGERPRINTS`), else its data-derived name."""
    if check.fingerprint is not None:
        return check.fingerprint
    return _PINNED_FINGERPRINTS.get((check.group, check.name), check.name)


#: The one line the router and the panel carry while the alert tables are
#: frozen after the copy and ``alert`` is not served from core: raises are
#: logged and kept in the alert module's per-process ledger, so there is no
#: stored set to route from or to list.
ALERTS_LOGGED_ONLY = (
    "alerts are logged only (alert tables frozen after the copy): "
    "the open set is this process's ledger, not stored alerts"
)


#: Row cap for reading the whole open set (the old queries had no limit).
_OPEN_ALERTS_LIMIT = 100_000


def _alerts_logged_only(store: Store) -> bool:
    """Whether raises are logged only: copied database, ``alert`` not on core."""
    return stood_down(store) and not on_core()


def _sync_alerts(store: Store, checks: list[CheckResult]) -> tuple[int, int, bool]:
    """Raise/refresh a ``watchdog:<group>`` alert per stale finding; resolve
    whatever went fresh again. Mirrors ``nursery.run_nursery_pass``'s
    per-source raise-then-resolve-stale sweep. A source that emitted zero
    checks this eval (finding-only groups, e.g. ``_layer2_checks``, go
    silent when everything's healthy — no group key at all) is still
    swept: any currently-open ``watchdog:<source>`` alert with no
    corresponding entry in ``by_group`` is resolved outright, so an
    all-quiet group doesn't strand its alerts (and downstream marker
    gripes) open forever.

    Returns ``(raised, resolved, degraded)`` — ``degraded`` is ``True`` iff
    at least one finding is a *first* sighting (``raise_alert``'s
    ``is_new``): a check that was ``ok`` (or didn't exist) last eval and is
    ``stale`` now. That, not "is anything currently stale", is the push
    policy's degradation signal — a standing, already-alerted condition
    must not re-trigger an off-cycle push every hour.
    """
    by_group: dict[str, list[CheckResult]] = {}
    for c in checks:
        by_group.setdefault(c.group, []).append(c)

    raised = 0
    resolved = 0
    degraded = False
    for group, group_checks in by_group.items():
        source = f"watchdog:{group}"
        live: list[str] = []
        for c in group_checks:
            if not c.is_finding:
                continue
            fp = check_fingerprint(c)
            live.append(fp)
            _ref_id, is_new = raise_alert(
                store,
                source=source,
                fingerprint=fp,
                # A data-derived finding headlines its instance
                # fingerprint (``tool_latency/put/finding``) — two
                # pair-alerts must not read as duplicates. A fixed-name
                # check keeps its check name: its pinned fingerprint can
                # be a full alert id (``graph_garden``'s is
                # ``watchdog:cadence/graph_garden``), which never
                # belonged in a title.
                title=(
                    f"[{group}] "
                    f"{c.fingerprint if c.fingerprint is not None else c.name}"
                    " stale"
                ),
                detail=c.detail,
                severity=c.severity,
            )
            raised += 1
            degraded = degraded or is_new
        resolved += resolve_stale_alerts(store, source=source, live_fingerprints=live)

    covered = {f"watchdog:{group}" for group in by_group}
    # Asked of the alert module, which answers from the layout that took the
    # raises: a source first seen after the copy lives only in its ledger.
    for source in open_alert_sources(store, like="watchdog:%"):
        if source in covered:
            continue
        resolved += resolve_stale_alerts(store, source=source, live_fingerprints=[])
    return raised, resolved, degraded


# ── remediation router: condition-linked gripe filing (§D Phase 2) ──────

#: Marker line the router's gripe body starts with — the exactly-once /
#: auto-close dedup key. A fresh scan of open gripes' body chunks for this
#: exact prefix (not an in-memory or app_settings map) is the single
#: source of truth every eval, so it survives a restart/crash between
#: evals. Keep the trailing space — the payload is ``<source>/<fingerprint>``.
_ROUTER_MARKER_PREFIX = "watchdog-condition: "

#: check-group → routing class. Everything not listed here falls through
#: to :data:`_ROUTER_DEFAULT_CLASS` ("outcome") — the catch-all for the
#: curated Layer-1 outcome groups (``ingest``, ``reading``, ``knowledge``,
#: ``autonomy``, ``infra``, …), so a newly-added outcome check needs zero
#: router edits, mirroring the rest of this module's zero-per-check-config
#: discipline.
_ROUTER_CLASS: dict[str, str] = {
    "cadence": "transient",
    "coherence": "config-drift",
    "discovery": "pipeline-stuck",
    "nursery-backlog": "backlog-nondraining",
    "tracked-source": "tracked-source",
}
_ROUTER_DEFAULT_CLASS = "outcome"

#: check-group → self-heal budget hours (age of the open watchdog alert,
#: i.e. time since ``created_at`` — the alert IS the "how long has this
#: persisted" clock; the router doesn't reinvent it). Groups not listed
#: fall through to the "outcome" class's warn/info split below.
_ROUTER_BUDGETS: dict[str, float] = {
    "cadence": 6.0,  # catch_up/self-heal gets first shot
    "coherence": 24.0,  # slow rot, exactly the class that rots
    "discovery": 12.0,
}

#: The "outcome" class's default budget for a warn-severity finding; an
#: info-severity outcome finding never gripes (``None``, see
#: :func:`_router_budget_hours`).
_ROUTER_OUTCOME_BUDGET_HOURS = 24.0

#: check-groups that NEVER route to a gripe regardless of age. Today just
#: ``meta`` — home of ``alert_backlog_rot`` (the "the response loop itself
#: is rotting" finding): a gripe about gripe-rot would feed the very rot
#: it reports, so the digest itself is the rail for this one.
_ROUTER_NEVER: frozenset[str] = frozenset({"meta"})

#: check-NAME (``CheckResult.name`` / alert fingerprint) → budget-hours
#: override, for the rare check that needs a different budget than its
#: group's default. Empty today — exceptions land here, not by editing
#: :data:`_ROUTER_BUDGETS` (which would move the whole group).
_ROUTER_OVERRIDES: dict[str, float] = {}

#: Max NEW gripes filed in one eval. Over-cap over-budget findings are
#: left for the next eval (logged, not lost) — a burst of simultaneous
#: conditions (e.g. a shared dependency going down) must not dump a wall
#: of gripes on one pass.
_ROUTER_FLOOD_CAP = 3

#: Nursery capped-backlog alert sources (each detector ends LIMIT 50 and
#: carries a true `total` in alert meta). These get ONE aggregate,
#: auto-closing marker gripe per category when the backlog is not
#: draining — a human hand-off, never an alert auto-resolve. Critical
#: nursery categories are intentionally excluded (they page in real-time).
#: A surfaced alert bound to a live gripe is dispositioned — someone owns
#: it — so it doesn't count toward "not draining" (gr488682).
_NURSERY_BACKLOG_SOURCES: frozenset[str] = frozenset(
    {"nursery:orphan", "nursery:stuck-doable", "nursery:child-failed-parked"}
)
#: Aggregate fingerprint for a non-draining nursery backlog (one per source).
_NURSERY_BACKLOG_FP = "backlog"
#: Synthetic router group for nursery backlog gripes (drives class/nudge).
_NURSERY_BACKLOG_GROUP = "nursery-backlog"
#: Slow-rot self-heal budget before a non-draining nursery backlog gripes.
_NURSERY_BACKLOG_BUDGET_HOURS = 24.0

#: Registry of non-watchdog alert sources that get a find-or-file tracker
#: gripe per ``(source, fingerprint)`` — source → self-heal budget hours.
#: Adding a source is one entry here, not a router branch. The marker scan
#: counts only live (non-retired, non-terminal) gripes, so a tracker that
#: was soft-deleted is simply not found and the next eval re-binds the
#: still-open alert to a fresh one; repeats dedup on the marker.
#: ``mode`` is ``"per-fingerprint"`` (one tracker per fingerprint — e.g.
#: one per OTS batch) or ``"aggregate"`` (one tracker per source, listing
#: the live fingerprints; closes only when every fingerprint has cleared —
#: e.g. N blocked quests are one gripe, not N).
_TRACKED_SOURCES: dict[str, tuple[float, str]] = {
    "nanopub_ots": (6.0, "per-fingerprint"),
    "quest_tick": (6.0, "aggregate"),
}
#: Marker fingerprint of an aggregate-mode tracker (one per source).
_TRACKED_AGG_FP = "all"
#: Synthetic router group for tracked-source gripes (drives class/nudge).
_TRACKED_GROUP = "tracked-source"


def _router_class(group: str) -> str:
    return _ROUTER_CLASS.get(group, _ROUTER_DEFAULT_CLASS)


def _router_budget_hours(name: str, group: str, severity: str) -> float | None:
    """Self-heal budget (hours) before ``name`` routes to a gripe, or
    ``None`` if it never should. Precedence: per-check override → the
    group's budget → the "outcome" class's warn/info split — mirrors
    :func:`_router_class`'s same group-first, catch-all-last shape."""
    if name in _ROUTER_OVERRIDES:
        return _ROUTER_OVERRIDES[name]
    if group in _ROUTER_NEVER:
        return None
    if group in _ROUTER_BUDGETS:
        return _ROUTER_BUDGETS[group]
    return _ROUTER_OUTCOME_BUDGET_HOURS if severity == _WARN else None


def _cadence_last_host(conn: Any, name: str) -> str:
    row = conn.execute(
        "SELECT last_host FROM scheduler_leases WHERE name = %s", (name,)
    ).fetchone()
    return str(row[0]) if row and row[0] else "unknown"


def _router_nudge(store: Store, cls: str, fingerprint: str) -> str:
    """The class-specific line appended after ``Class: <cls>.`` in a filed
    gripe's body (module docstring's Piece 1 template). Opens its own
    read-only connection for the (rare, gripe-filing-only) lookups it
    needs — deliberately never shares the caller's write transaction, so a
    defensive rollback inside :func:`_diagnose_embed_pipeline` can never
    abort the gripe INSERT alongside it."""
    if cls == "config-drift":
        return (
            "intended-on but silent — check service_config prio rows for "
            f"{fingerprint} and the host units' env; the exact toggle is "
            "`precis service …` / the /factory console."
        )
    if cls == "transient":
        with store.pool.connection() as conn:
            last_host = _cadence_last_host(conn, fingerprint)
        return (
            f"cadence {fingerprint} stopped firing past its own "
            "interval+margin and outlived catch_up — check scheduler_leases "
            f"+ worker_logs on {last_host}."
        )
    if cls == "pipeline-stuck":
        if fingerprint == _EMBED_BACKLOG_KEY:
            with store.pool.connection() as conn:
                return _diagnose_embed_pipeline(conn)
        return (
            "backlog not draining past budget — check the corresponding "
            f"worker pass's worker_logs for {fingerprint}."
        )
    if cls == "backlog-nondraining":
        return (
            "capped backlog not draining past budget — this is prod-ops "
            "disposition (triage/close the underlying todos), not a code "
            "fix. The count is in the gripe body; nursery auto-resolves "
            "each item as it's fixed and this gripe auto-closes when the "
            "category fully clears."
        )
    if cls == "tracked-source":
        return (
            "this alert source has no other owner — read the alert "
            '(get {"path": "alert/get", "id": "<source>/<fingerprint>"}) for the '
            "cause. Repeat raises dedup onto this gripe, and it auto-closes "
            "when the alert clears."
        )
    return (
        f"pulse-probe outcome {fingerprint!r} missed its freshness window — "
        "check the underlying pass's worker_logs."
    )


# STATUS values the marker scan below treats as "still live" — every
# non-terminal stage of the gripe lifecycle. Mirrors the canonical
# vocabulary in ``precis_web.routes.gripes`` (``STATUS_VALUES`` /
# ``TERMINAL_VALUES = ("done", "wontfix")``); duplicated locally rather
# than imported because ``precis.workers`` -> ``precis_web`` is a
# forbidden edge under the import-linter contracts. A human/agent
# triaging a router-filed marker gripe (``open`` -> ``triaged`` etc.) is
# a normal backlog action and must not make the scan blind to it — only
# ``done``/``wontfix`` (deliberately closed) drop out.
_MARKER_GRIPE_LIVE_STATUSES: tuple[str, ...] = (
    "open",
    "triaged",
    "fixing",
    "ready_for_fix",
    "in_review",
    "verify",
    "auto_verify",
    "user_verify",
    "needs_spec",
    "parked",
)


def _open_marker_gripes(store: Store) -> dict[tuple[str, str], int]:
    """``{(source, fingerprint): gripe_ref_id}`` for every currently live
    (:data:`_MARKER_GRIPE_LIVE_STATUSES`, not deleted) gripe whose body
    starts with the :data:`_ROUTER_MARKER_PREFIX` marker line — the
    single scan both the dedup-before-file check and the auto-close
    sweep read, so the two can't drift (one query, one truth, every
    eval). "Live" is any non-terminal STATUS, not just ``open``: a
    marker gripe that's been triaged (or further along) still tracks a
    real condition and must keep suppressing duplicate filing / stay
    eligible for auto-close; only ``done``/``wontfix`` (a deliberate
    resolution) drop out, so a legitimate re-file is still possible if
    the condition recurs after one of those."""
    with store.pool.connection() as conn:
        return _open_marker_gripes_on(conn)


def _open_marker_gripes_on(conn: Any) -> dict[tuple[str, str], int]:
    """:func:`_open_marker_gripes` on an open ``conn``."""
    rows = conn.execute(
        """
        SELECT r.ref_id, c.text
          FROM refs r
          JOIN chunks c
                 ON c.ref_id = r.ref_id
                AND c.chunk_kind = 'gripe_body' AND c.ord = 0
          JOIN ref_tags rt ON rt.ref_id = r.ref_id
          JOIN tags t ON t.tag_id = rt.tag_id
         WHERE r.kind = 'gripe' AND r.retired_at IS NULL
           AND t.namespace = 'STATUS' AND t.value = ANY(%s)
           AND c.text LIKE %s
        """,
        (list(_MARKER_GRIPE_LIVE_STATUSES), f"{_ROUTER_MARKER_PREFIX}%"),
    ).fetchall()
    out: dict[tuple[str, str], int] = {}
    for gripe_ref_id, text in rows:
        first_line = (text or "").splitlines()[0] if text else ""
        condition = first_line[len(_ROUTER_MARKER_PREFIX) :].strip()
        source, _, fingerprint = condition.partition("/")
        if source and fingerprint:
            out[(source, fingerprint)] = int(gripe_ref_id)
    return out


def _tracked_among(conn: Any, alert_ids: list[int]) -> set[int]:
    """``alert_ids`` bound to a live gripe, via ``conn`` — see
    :func:`_tracked_alert_ids` for the predicate's meaning."""
    if not alert_ids:
        return set()
    rows = conn.execute(
        """
            SELECT DISTINCT a.ref_id
              FROM refs a
              JOIN links l
                ON a.ref_id IN (l.src_ref_id, l.dst_ref_id)
              JOIN refs g
                ON g.ref_id IN (l.src_ref_id, l.dst_ref_id)
               AND g.ref_id <> a.ref_id
               AND g.kind = 'gripe'
               AND g.retired_at IS NULL
             WHERE a.ref_id = ANY(%s)
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rt
                      JOIN tags t ON t.tag_id = rt.tag_id
                     WHERE rt.ref_id = g.ref_id
                       AND t.namespace = 'STATUS'
                       AND t.value = ANY(%s))
            """,
        (list(alert_ids), ["done", "wontfix"]),
    ).fetchall()
    return {int(r[0]) for r in rows}


def _tracked_alert_ids(store: Store, alert_ids: list[int]) -> set[int]:
    """Alert ref ids already bound to a live gripe — any link in either
    direction to a non-retired, non-terminal (not ``done``/``wontfix``)
    gripe. A dispositioned condition is owned work, not unhandled backlog:
    it must not feed the nursery-backlog aggregate's "not draining"
    verdict (gr488682 — a parked leaf with a live tracker kept the
    category's marker gripe open forever). A dead tracker releases the
    binding, exactly like the marker scan's live-status rule."""
    if not alert_ids:
        return set()
    with store.pool.connection() as conn:
        return _tracked_among(conn, alert_ids)


def _auto_close_marker_gripe(
    store: Store, gripe_id: int, source: str, fingerprint: str
) -> None:
    """One marker gripe whose condition cleared (no live open watchdog
    alert for its ``(source, fingerprint)`` — ``resolve_stale_alerts``
    already closed the alert this eval): a normal close through
    :func:`precis.workers.auto_gripe.close_auto_gripe` (``resolved:``
    comment + ``STATUS:done``, never a soft delete). ``STATUS:done``
    drops it out of :func:`_open_marker_gripes`, so a recurrence files a
    fresh gripe."""
    from precis.workers.auto_gripe import close_auto_gripe

    close_auto_gripe(
        store,
        gripe_id,
        reason=f"health_digest condition {source}/{fingerprint} returned fresh",
        last_seen=datetime.now(UTC),
    )


def _file_router_gripe(
    store: Store,
    *,
    source: str,
    fingerprint: str,
    group: str,
    title: str,
    detail: str,
    created_at: datetime,
    budget_hours: float,
    score: float | None = None,
) -> int:
    """Insert one condition-linked gripe (marker-line protocol — module
    docstring's Piece 1 template). Direct store insert-ref + body chunk +
    ``STATUS:open`` tag, mirroring ``workers/backlog_groom.py``'s
    worker-side ref-creation pattern (not ``file_gripe_readonly`` — that
    SQL function exists so an ``agent_ro`` connection can still file a
    gripe; this background pass already runs write-capable). ``score``
    is the filing ``dispatch_score`` (gr604593); defaults to
    :data:`~precis.workers.auto_gripe.AUTO_SCORE`."""
    from precis.store.types import ChunkInsert, Tag
    from precis.utils.dispatch_score import SCORE_META_KEY
    from precis.workers.auto_gripe import AUTO_SCORE

    cls = _router_class(group)
    nudge = _router_nudge(store, cls, fingerprint)
    body = (
        f"{_ROUTER_MARKER_PREFIX}{source}/{fingerprint}\n"
        f"{title}\n{detail}\n"
        f"First seen: {created_at.isoformat()}  ·  filed after "
        f"{budget_hours:.0f}h self-heal budget.\n"
        f"Class: {cls}. {nudge}\n"
        "This gripe auto-closes when the check returns fresh (health_digest router)."
    )
    tag = "alert:" + source if group == _TRACKED_GROUP else "watchdog"
    gripe_title = f"[{tag}] {source}/{fingerprint}: {title}"
    if len(gripe_title) > 200:
        gripe_title = gripe_title[:197].rstrip() + "…"
    score = AUTO_SCORE if score is None else float(score)
    with store.tx() as conn:
        ref = store.insert_ref(
            kind="gripe",
            slug=None,
            title=gripe_title,
            meta={SCORE_META_KEY: score},
            conn=conn,
        )
        store.chunks.insert_chunks(
            ref.id,
            [ChunkInsert(ord=0, text=body, meta={"chunk_kind": "gripe_body"})],
            conn=conn,
        )
        store.add_tag(
            ref.id,
            Tag.closed("STATUS", "open"),
            set_by="system",
            replace_prefix=True,
            conn=conn,
        )
        store.add_tag(
            ref.id, Tag.open("origin:health-digest-router"), set_by="system", conn=conn
        )
    log.info(
        "health_digest: router filed gripe id=%d for %s/%s (age > %.0fh budget)",
        ref.id,
        source,
        fingerprint,
        budget_hours,
    )
    return int(ref.id)


def _router_score(severity: str | None) -> float:
    """Filing score: critical conditions at CRIT_SCORE, the rest at
    AUTO_SCORE (precis.workers.auto_gripe; ruling 2026-10-18)."""
    from precis.workers.auto_gripe import AUTO_SCORE, CRIT_SCORE

    return CRIT_SCORE if severity == "critical" else AUTO_SCORE


def _route_findings(store: Store) -> frozenset[tuple[str, str]]:
    """The remediation router: condition-linked gripe filing with
    exactly-once + auto-close, self-heal-budget suppression, and a
    per-eval flood cap (module docstring's Piece 1). Runs after
    :func:`_sync_alerts`, so it reads the just-synced open
    ``watchdog:<group>`` alert set — an alert's ``created_at`` is already
    "how long has this condition persisted", so the router reads it
    rather than keeping its own clock.

    Returns the pairs that carry an open marker gripe after this eval
    (auto-closes removed, new files added): ``(group, fingerprint)`` for
    watchdog checks — the fingerprint is the alert's, i.e.
    :func:`check_fingerprint`, which for a data-derived finding carries
    the instance (``tool_latency/put/finding``) while the check's name
    stays fixed — plus ``(source, fingerprint)`` for per-fingerprint
    tracked sources, ``(source, "all")`` for aggregate ones and
    ``("nursery-backlog", source)`` for nursery backlogs. Used only to
    prefix a routed finding louder in the push-rendered digest
    (``⛳ gripe filed:``); the marker scan itself, not this return value,
    is the actual source of truth (see :func:`_open_marker_gripes`).
    """
    if _alerts_logged_only(store):
        # Routing waits for the core alert kind. The ledger's first-seen
        # time restarts with the process, so it is no age clock for the
        # self-heal budgets, and marker gripes are neither filed nor
        # auto-closed from it (they stay as they are).
        log.info("health_digest: remediation router idle: %s", ALERTS_LOGGED_ONLY)
        return frozenset()

    # The open, unacked set as the alert module reads it (the layout that
    # took the raises), shaped as the old query's rows.
    alert_rows = [
        (
            a["ref_id"],
            a["source"],
            a["fingerprint"],
            a["created_at"],
            a["title"],
            a["detail"],
            a["severity"],
            a["total"],
        )
        for a in list_open_alerts(store, limit=_OPEN_ALERTS_LIMIT)
        if a["source"]
        and a["fingerprint"]
        and (
            str(a["source"]).startswith("watchdog:")
            or a["source"] in _NURSERY_BACKLOG_SOURCES
            or a["source"] in _TRACKED_SOURCES
        )
    ]

    marker_gripes = _open_marker_gripes(store)

    # ``live_conditions`` is the auto-close sweep's truth set. A nursery
    # backlog row aggregates onto its category's single ``(source,
    # "backlog")`` marker slot (never a per-ref fingerprint) — everything
    # else keeps its per-(source, fingerprint) identity as before. Also
    # accumulate, per nursery source, the surfaced count / true total /
    # oldest ``created_at`` needed to file (or skip) the one aggregate
    # gripe below.
    live_conditions: set[tuple[str, str]] = set()
    nursery_agg: dict[str, dict[str, Any]] = {}
    # aggregate-mode tracked sources: source -> [(created_at, fingerprint)]
    tracked_agg: dict[str, list[tuple[datetime, str]]] = {}
    # Nursery per-ref alerts bound to a live tracker gripe are
    # dispositioned, not unhandled backlog: they don't count toward the
    # aggregate's live/surfaced/oldest, so a category whose every surfaced
    # condition is owned reads clear (and its marker gripe auto-closes).
    nursery_tracked = _tracked_alert_ids(
        store,
        [int(r[0]) for r in alert_rows if str(r[1]) in _NURSERY_BACKLOG_SOURCES],
    )
    for _rid, source, fp, created_at, _title, _detail, _severity, total in alert_rows:
        source = str(source)
        fp = str(fp)
        if source in _NURSERY_BACKLOG_SOURCES:
            if int(_rid) in nursery_tracked:
                continue
            live_conditions.add((source, _NURSERY_BACKLOG_FP))
            agg = nursery_agg.setdefault(
                source, {"surfaced": 0, "total": 0, "oldest": created_at}
            )
            agg["surfaced"] += 1
            agg["total"] = max(
                agg["total"], int(total) if total is not None else agg["surfaced"]
            )
            if agg["oldest"] is None or (
                created_at is not None and created_at < agg["oldest"]
            ):
                agg["oldest"] = created_at
        elif _TRACKED_SOURCES.get(source, (0.0, ""))[1] == "aggregate":
            live_conditions.add((source, _TRACKED_AGG_FP))
            tracked_agg.setdefault(source, []).append((created_at, fp))
        else:
            live_conditions.add((source, fp))

    # Auto-close sweep: a marker gripe whose condition is no longer a live
    # open watchdog alert — the check went fresh, resolve_stale_alerts
    # already closed the alert above in _sync_alerts.
    for (source, fingerprint), gripe_id in list(marker_gripes.items()):
        if (source, fingerprint) in live_conditions:
            continue
        try:
            _auto_close_marker_gripe(store, gripe_id, source, fingerprint)
        except Exception:
            log.exception(
                "health_digest: router failed to auto-close gripe id=%d (%s/%s)",
                gripe_id,
                source,
                fingerprint,
            )
            continue
        del marker_gripes[(source, fingerprint)]

    # File: over-budget open alerts not already carrying a marker gripe,
    # oldest condition first, bounded by the flood cap.
    filed = 0
    routed: set[tuple[str, str]] = set()
    for (
        _ref_id,
        source,
        fingerprint,
        created_at,
        title,
        detail,
        severity,
        _total,
    ) in sorted(alert_rows, key=lambda row: row[3]):
        source = str(source)
        fingerprint = str(fingerprint)
        # Nursery backlog rows never file per-ref — handled in aggregate,
        # below, after this watchdog loop.
        if source in _NURSERY_BACKLOG_SOURCES:
            continue
        if source in tracked_agg:
            continue  # aggregate mode — filed once per source, below
        budget: float | None
        if source in _TRACKED_SOURCES:
            group = _TRACKED_GROUP
            budget = _TRACKED_SOURCES[source][0]
        else:
            group = source.removeprefix("watchdog:")
            budget = _router_budget_hours(fingerprint, group, severity or _WARN)
        if budget is None:
            continue
        age = _hours_since(created_at)
        if age is None or age <= budget:
            continue
        routed_key = (
            (source, fingerprint) if group == _TRACKED_GROUP else (group, fingerprint)
        )
        if (source, fingerprint) in marker_gripes:
            routed.add(routed_key)
            continue
        if filed >= _ROUTER_FLOOD_CAP:
            log.warning(
                "health_digest: router flood cap (%d) hit — %s/%s over "
                "budget (%.1fh > %.0fh) held for next eval",
                _ROUTER_FLOOD_CAP,
                source,
                fingerprint,
                age,
                budget,
            )
            continue
        try:
            _file_router_gripe(
                store,
                source=source,
                fingerprint=fingerprint,
                group=group,
                title=title,
                detail=detail or "",
                created_at=created_at,
                budget_hours=budget,
                score=_router_score(severity),
            )
        except Exception:
            log.exception(
                "health_digest: router failed to file gripe for %s/%s",
                source,
                fingerprint,
            )
            continue
        filed += 1
        routed.add(routed_key)

    # Aggregate-mode tracked sources: ONE tracker per source, listing the
    # live fingerprints; closes (auto-close sweep above) only when none
    # of its alerts is open any more.
    for source, items in tracked_agg.items():
        budget = _TRACKED_SOURCES[source][0]
        oldest = min(c for c, _ in items if c is not None)
        age = _hours_since(oldest)
        if age is None or age <= budget:
            continue
        if (source, _TRACKED_AGG_FP) in marker_gripes:
            routed.add((source, _TRACKED_AGG_FP))
            continue
        if filed >= _ROUTER_FLOOD_CAP:
            log.warning(
                "health_digest: router flood cap (%d) hit — %s held for next eval",
                _ROUTER_FLOOD_CAP,
                source,
            )
            continue
        fps = sorted(fp for _, fp in items)
        try:
            _file_router_gripe(
                store,
                source=source,
                fingerprint=_TRACKED_AGG_FP,
                group=_TRACKED_GROUP,
                title=f"{len(fps)} open alert(s) from {source}",
                detail="Live fingerprints when filed:\n"
                + "\n".join(f"- {fp}" for fp in fps),
                created_at=oldest,
                budget_hours=budget,
            )
        except Exception:
            log.exception("health_digest: router failed to file gripe for %s", source)
            continue
        filed += 1
        routed.add((source, _TRACKED_AGG_FP))

    # Nursery backlog aggregates: ONE marker gripe per non-draining
    # category, never per ref — the exact per-leaf noise this design
    # forbids (each capped detector already surfaces up to 50 individual
    # per-ref alerts of its own; those stay per-ref, only the "is this
    # category draining" verdict is aggregated here).
    for source, agg in nursery_agg.items():
        oldest = agg["oldest"]
        age = _hours_since(oldest)
        if age is None or age <= _NURSERY_BACKLOG_BUDGET_HOURS:
            continue
        if (source, _NURSERY_BACKLOG_FP) in marker_gripes:
            routed.add((_NURSERY_BACKLOG_GROUP, source))
            continue
        if filed >= _ROUTER_FLOOD_CAP:
            log.warning(
                "health_digest: router flood cap (%d) hit — %s/%s over "
                "budget (%.1fh > %.0fh) held for next eval",
                _ROUTER_FLOOD_CAP,
                source,
                _NURSERY_BACKLOG_FP,
                age,
                _NURSERY_BACKLOG_BUDGET_HOURS,
            )
            continue
        total = int(agg["total"])
        surfaced = int(agg["surfaced"])
        title = f"{source}: backlog not draining ({total} live, {surfaced} surfaced)"
        detail = (
            f"{total} live conditions ({surfaced} surfaced, oldest {age:.0f}h) "
            f"and not draining past the {_NURSERY_BACKLOG_BUDGET_HOURS:.0f}h "
            "budget — prod-ops disposition (triage/close the underlying todos)."
        )
        try:
            _file_router_gripe(
                store,
                source=source,
                fingerprint=_NURSERY_BACKLOG_FP,
                group=_NURSERY_BACKLOG_GROUP,
                title=title,
                detail=detail,
                created_at=oldest,
                budget_hours=_NURSERY_BACKLOG_BUDGET_HOURS,
            )
        except Exception:
            log.exception(
                "health_digest: router failed to file nursery-backlog gripe for %s",
                source,
            )
            continue
        filed += 1
        routed.add((_NURSERY_BACKLOG_GROUP, source))
    return frozenset(routed)


# ── checks snapshot + agent-facing health panel ─────────────────────────


def _check_to_json(c: CheckResult) -> dict[str, Any]:
    return {
        "group": c.group,
        "name": c.name,
        "status": c.status,
        "detail": c.detail,
        "severity": c.severity,
        "age_hours": c.age_hours,
        "id": f"watchdog:{c.group}/{check_fingerprint(c)}",
    }


def _store_checks_snapshot(store: Store, checks: list[CheckResult]) -> None:
    """Persist this eval's full check set as JSON under
    :data:`CHECKS_SNAPSHOT_KEY` — one ``app_settings`` row both the MCP
    and web processes read (no cross-process cache). The backlog checks
    cost ~30 s of full-table scans (D3), so the panel reads the snapshot
    with its age rather than recomputing."""
    import json

    from precis.budget import settings as app_settings

    payload = {
        "computed_at": datetime.now(UTC).isoformat(),
        "checks": [_check_to_json(c) for c in checks],
    }
    app_settings.set_setting(store, CHECKS_SNAPSHOT_KEY, json.dumps(payload))


def _load_checks_snapshot(store: Store) -> dict[str, Any] | None:
    import json

    from precis.budget import settings as app_settings

    raw = app_settings.get_setting(store, CHECKS_SNAPSHOT_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) and "checks" in data else None


@contextmanager
def _conn_or_pool(store: Store, conn: Any | None) -> Iterator[Any]:
    """Yield ``conn`` when the caller already holds one (``/status``'s
    request-shared connection), else a fresh pooled connection."""
    if conn is not None:
        yield conn
    else:
        with store.pool.connection() as pooled:
            yield pooled


#: Open critical alerts the panel names by id (the count covers the rest).
_PANEL_CRITICAL_CAP = 10

#: :data:`_FRESHNESS_CHECKS` whose verdict :func:`_layer1_checks` overrides
#: (``chunks_classified``: the ``service_config`` gate and the eligible-pool
#: probe). :func:`health_panel`'s live re-probe sees only the raw marker age,
#: so it may refresh these rows to ``ok`` but never overwrite the snapshot's
#: verdict with a raw ``stale``. A pool that refills mid-hour therefore
#: reads ``ok`` on the panel until the next eval (at most one cadence).
#: With no snapshot row yet, the raw live reading is shown.
_EVAL_GATED_FRESHNESS = frozenset({"chunks_classified"})


_FLOW_CHECK_HINTS = ("backlog", "completing", "throughput", "flow", "drain", "queue")


def _cluster_utilisation_lines(store: Store, cap: int) -> list[str] | None:
    """Amber utilisation: executors idle beside queued work (live probe)."""
    try:
        from precis import health_checks

        with store.pool.connection() as conn:
            lanes = health_checks.idle_lanes(conn)
    except Exception:  # pragma: no cover - utilisation read is best-effort
        log.debug("health briefing: utilisation unavailable", exc_info=True)
        return None
    out = []
    for lane in lanes[:cap]:
        if lane.all_paused:
            out.append(
                f"{lane.executor}: {lane.queued} queued behind a paused "
                f"parent, oldest {lane.oldest_queued_minutes}m"
            )
        else:
            out.append(
                f"{lane.executor}: idle with {lane.queued} queued, oldest "
                f"{lane.oldest_queued_minutes}m, no claim in the last hour"
            )
    return out


def _cluster_wait_lines(store: Store, cap: int) -> list[str]:
    """Amber waits: work items past the nursery long-wait threshold."""
    try:
        from precis.workers.nursery import _detect_long_waits

        symptoms = _detect_long_waits(store)
    except Exception:  # pragma: no cover - waits read is best-effort
        log.debug("health briefing: waits unavailable", exc_info=True)
        return []
    return [f"{(sym.detail or sym.title).split(';')[0]}" for sym in symptoms[:cap]]


def health_briefing(
    store: Store, *, panel: dict[str, Any] | None = None, cap: int = 8
) -> dict[str, list[str]]:
    """Compose the amber operator briefing shared by /health and the cast."""
    if panel is None:
        panel = health_panel(store)
    if panel.get("snapshot_age_hours") is None:
        return {}

    attention: list[str] = []
    flow: list[str] = []
    snapshot_utilisation: list[str] = []
    for c in panel.get("checks") or []:
        if c.get("status") in (None, "ok") or c.get("severity") != "warn":
            continue
        name = str(c.get("name") or "check").strip()
        detail = " ".join(str(c.get("detail") or "").split())
        line = name + (f" — {detail}" if detail else "")
        if name == "lanes_idle_beside_queue":
            snapshot_utilisation.append(line)
        elif any(hint in name.lower() for hint in _FLOW_CHECK_HINTS):
            flow.append(line)
        else:
            attention.append(line)

    utilisation = _cluster_utilisation_lines(store, cap)

    return {
        "attention": attention[:cap],
        "utilisation": snapshot_utilisation if utilisation is None else utilisation,
        "flow": flow[:cap],
        "waits": _cluster_wait_lines(store, cap),
    }


def health_panel(store: Store, conn: Any | None = None) -> dict[str, Any]:
    """The per-subsystem health read — agent (``id='/health'``) and web
    (``/status`` Health sub-tab) render literally this object.

    Same states ``/status`` and the digest show, in one call, without the
    expensive part: every check comes from the last eval's snapshot
    (hourly; ``snapshot_age_hours`` says how old), except the cheap
    :data:`_FRESHNESS_CHECKS` probes and ``hosts_alive``, which are re-run
    live and overlay their snapshot rows. ``checks`` is a list of the snapshot's JSON
    shape (``group``/``name``/``status``/``detail``/``severity``/
    ``age_hours``/``id``) with a ``live`` flag; the ``id`` is the
    registered failure id (``watchdog:<group>/<fingerprint>``), so a
    stale row can be followed straight to its rule and its open alert.
    ``open_alerts`` is the open-alert count by severity; ``open_critical``
    names the open critical alerts (``ref_id``/``title``, newest first,
    capped at :data:`_PANEL_CRITICAL_CAP`) so a count is never the only
    trace of a page (gr489194). Both come from the alert module's reader;
    ``alerts_note`` is :data:`ALERTS_LOGGED_ONLY` while raises are only
    logged (copied database, ``alert`` not on core), else ``None``. Returns
    ``snapshot_age_hours=None`` and an empty ``checks`` list when no
    eval has run yet (a fresh install) — never raises.

    ``conn`` lets a caller with an already-open connection (the
    ``/status`` route's request-shared one) run the live reads on it
    instead of checking out two more pooled connections.
    """
    snap = _load_checks_snapshot(store)
    checks: list[dict[str, Any]] = []
    computed_at: datetime | None = None
    if snap is not None:
        try:
            computed_at = datetime.fromisoformat(str(snap.get("computed_at")))
            if computed_at.tzinfo is None:
                computed_at = computed_at.replace(tzinfo=UTC)
        except ValueError:
            computed_at = None
        checks = [dict(c, live=False) for c in snap["checks"] if isinstance(c, dict)]

    try:
        with _conn_or_pool(store, conn) as c:
            live = _freshness_layer1(c)
            # gr489195: one indexed heartbeat read (sub-ms on prod) — a
            # host back from dark must not read dark for up to an hour.
            live.append(_check_hosts_alive(c))
    except Exception:
        log.exception("health_panel: live freshness probes raised")
        live = []
    by_id = {c.get("id"): i for i, c in enumerate(checks)}
    for c in live:
        row = dict(_check_to_json(c), live=True)
        idx = by_id.get(row["id"])
        if idx is None:
            checks.append(row)
        elif c.name in _EVAL_GATED_FRESHNESS and c.status != "ok":
            # gr489780: the raw marker age is only half this check; the
            # eval's gate/pool override lives in the snapshot row, so a
            # live "stale" must not overwrite its "backlog drained".
            continue
        else:
            checks[idx] = row

    # Open alerts (acked ones included, as before) from the alert module,
    # which answers from the layout that took the raises.
    open_by_sev: dict[str, int] = {}
    open_critical: list[dict[str, Any]] = []
    note: str | None = None
    try:
        note = ALERTS_LOGGED_ONLY if _alerts_logged_only(store) else None
        alerts = list_open_alerts(store, limit=_OPEN_ALERTS_LIMIT, include_acked=True)
        for a in alerts:
            sev = str(a["severity"] or "warn")
            open_by_sev[sev] = open_by_sev.get(sev, 0) + 1
        open_critical = [
            {"ref_id": a["ref_id"], "title": a["title"] or ""}
            for a in alerts
            if a["severity"] == "critical"
        ][:_PANEL_CRITICAL_CAP]
    except Exception:
        log.exception("health_panel: open-alert read raised")

    return {
        "computed_at": computed_at,
        "snapshot_age_hours": _hours_since(computed_at),
        "checks": checks,
        "open_alerts": open_by_sev,
        "open_critical": open_critical,
        "alerts_note": note,
    }


# ── push policy: pure template, daily heartbeat + on-degradation ────────


def _render_digest(
    checks: list[CheckResult],
    *,
    routed: frozenset[tuple[str, str]] = frozenset(),
) -> str:
    """Pure-template digest body — grouped, worst/oldest first, age shown.

    ``routed`` (``(group, fingerprint)`` pairs for watchdog checks, from
    :func:`_route_findings`) prefixes a stale line ``⛳ gripe filed:`` —
    the age-escalation observability the router's proposal asks for: a
    routed finding must stand out in the push body, not just exist as a
    gripe an operator has to go looking for. The match is on
    :func:`check_fingerprint`, not the check name — a data-derived
    finding's name stays the fixed check name while its fingerprint
    carries the instance (``tool_latency/put/finding``), so a name match
    would silently drop the marker for every per-pair tracker.

    No LLM anywhere in this module (asserted by
    ``tests/workers/test_health_digest.py``) — the digest must still send
    when the LLM/agent fleet is down."""
    stale = [c for c in checks if c.status == "stale"]
    unknown = [c for c in checks if c.status == "unknown"]
    if not stale and not unknown:
        return "✅ health_digest: all green (" + str(len(checks)) + " checks)"

    lines: list[str] = []
    if stale:
        # Worst/oldest first: warn before info, then oldest age first.
        ordered = sorted(
            stale,
            key=lambda c: (
                0 if c.severity == _WARN else 1,
                -(c.age_hours if c.age_hours is not None else 1e9),
            ),
        )
        lines.append(f"⚠️ {len(stale)} stale check(s):")
        for c in ordered:
            age = f" [{c.age_hours:.1f}h]" if c.age_hours is not None else ""
            fp = check_fingerprint(c)
            marker = "⛳ gripe filed: " if (c.group, fp) in routed else ""
            # A data-derived finding shows its instance fingerprint
            # (``infra/tool_latency/put/finding``); a fixed-name check's
            # fingerprint can be a legacy pin (``graph_garden``'s is a
            # full alert id), so it keeps the plain ``group/name`` label.
            label = (
                f"{c.group}/{fp}"
                if c.fingerprint is not None
                else (f"{c.group}/{c.name}")
            )
            lines.append(f"  - {marker}({c.severity}) {label}{age}: {c.detail}")
    if unknown:
        lines.append(f"❓ {len(unknown)} check(s) could not run (probe error):")
        for c in unknown:
            lines.append(f"  - {c.group}/{c.name}: {c.detail}")
    ok_n = len(checks) - len(stale) - len(unknown)
    lines.append(f"({ok_n}/{len(checks)} checks green)")
    return "\n".join(lines)


def _select_push_body(
    checks: list[CheckResult],
    *,
    routed: frozenset[tuple[str, str]] = frozenset(),
    doctor_report: DoctorReport | None = None,
) -> str:
    """Pure push-body selection (``docs/backlog/doctor-tick-report.md``
    item 3) — no DB, no I/O, so the fallback law is provable without a
    store.

    The doctor-authored report replaces the template body only when a
    fresh report was found (the caller has already applied
    ``doctor_report.FRESH_WINDOW`` and failure-isolated the lookup) AND
    it has a non-empty body. The all-green heartbeat stays
    template-only **regardless** of any doctor report — it's the
    dead-man proof, not a report, so it must never be suppressed or
    replaced. Every other path (no report, stale report, empty report,
    lookup failure surfaced as ``None``) falls through to the exact same
    ``_render_digest`` call the pre-cutover code made, byte-identical."""
    template = _render_digest(checks, routed=routed)
    all_green = not any(c.status in ("stale", "unknown") for c in checks)
    if all_green or doctor_report is None or not doctor_report.body.strip():
        return template
    return (
        f"🩺 doctor report — {doctor_report.headline}\n\n"
        f"{doctor_report.body}\n\n"
        "(doctor-authored report; template digest below was suppressed "
        "while this report is fresh)"
    )


def _lookup_fresh_doctor_report(store: Store) -> DoctorReport | None:
    """Best-effort fresh doctor report for the push-body selector.

    Failure-isolated on purpose: an import error, a DB blip, a schema
    surprise on the doctor's own report draft — none of it may block the
    digest send. Any exception here degrades to ``None``, which
    :func:`_select_push_body` treats exactly like "no report exists"
    (design law 9: the digest must send when the LLM/fleet is down)."""
    try:
        from precis.workers import doctor_report

        return doctor_report.latest_report(store, max_age=doctor_report.FRESH_WINDOW)
    except Exception:
        log.exception(
            "health_digest: doctor report lookup failed, falling back to template"
        )
        return None


def _last_push_at(store: Store) -> datetime | None:
    from precis.budget import settings as app_settings

    raw = app_settings.get_setting(store, LAST_PUSH_KEY)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _stamp_pushed(store: Store) -> None:
    from precis.budget import settings as app_settings

    app_settings.set_setting(store, LAST_PUSH_KEY, datetime.now(UTC).isoformat())


def _maybe_push(
    store: Store,
    checks: list[CheckResult],
    *,
    degraded: bool,
    routed: frozenset[tuple[str, str]] = frozenset(),
) -> bool:
    """Push the digest when (a) the daily heartbeat is due, or (b) the
    finding set just degraded. Returns ``True`` iff a push was queued."""
    last_push = _last_push_at(store)
    heartbeat_due = (
        last_push is None
        or (datetime.now(UTC) - last_push).total_seconds()
        >= HEARTBEAT_INTERVAL_HOURS * 3600
    )
    if not (heartbeat_due or degraded):
        return False
    # Belt-and-suspenders: _lookup_fresh_doctor_report already isolates its
    # own failures, but the push must go out even if that isolation itself
    # somehow doesn't — the digest send is the one thing that may never be
    # blocked by the doctor-report read.
    try:
        doctor_report = _lookup_fresh_doctor_report(store)
    except Exception:
        log.exception("health_digest: doctor report lookup raised past its own guard")
        doctor_report = None
    body = _select_push_body(checks, routed=routed, doctor_report=doctor_report)
    # Keep the "degraded" marker whenever the finding set degraded, even
    # when the daily heartbeat also happens to be due at the same moment —
    # dropping it just because the heartbeat coincided would hide the more
    # important fact in the title.
    title = "health_digest: degraded" if degraded else "health_digest"
    pushed = queue_ops_message(store, title, body, reason="health_digest")
    # Only stamp last_push when a push actually went out — queue_ops_message
    # returns False (no-op) when PRECIS_OPS_ALERT_TARGET is unset, and a dark
    # target must not silently arm the 24h heartbeat clock while nothing
    # ever gets pushed. NOTE: queue_ops_message currently returns True
    # unconditionally once a target IS configured, even if the DB write
    # inside its try/except raised — that pre-existing quirk (a push can
    # read as "sent" when it wasn't) is out of scope here.
    if pushed:
        _stamp_pushed(store)
    return pushed


# ── dead-man ping ─────────────────────────────────────────────────────


def _ping_deadman() -> None:
    """Fire-and-forget GET of ``PRECIS_DEADMAN_PING_URL`` (SSRF-guarded by
    default; opt-in bypass for a LAN target via
    :data:`DEADMAN_ALLOW_PRIVATE_ENV`, see :func:`_ping_deadman_private`).

    Dark unless the operator sets the env var. A failing ping only logs a
    warning — it must never fail the pass (the external service alarming
    on missed pings, not this call succeeding, is the whole point)."""
    url = os.environ.get(DEADMAN_PING_URL_ENV, "").strip()
    if not url:
        return
    allow_private = os.environ.get(DEADMAN_ALLOW_PRIVATE_ENV, "").strip() == "1"
    try:
        if allow_private:
            _ping_deadman_private(url)
        else:
            from precis.utils.http import http_client
            from precis.utils.safe_fetch import safe_get

            with http_client(
                timeout=10.0, user_agent="precis-mcp/health_digest"
            ) as client:
                safe_get(client, url)
    except Exception as exc:
        from precis.utils.safe_fetch import SsrfBlocked

        if isinstance(exc, SsrfBlocked):
            log.warning(
                "health_digest: dead-man ping to %s blocked by the SSRF guard "
                "(private/loopback/LAN target) — set %s=1 to allow a LAN "
                "dead-man's-switch target (see docs/runbooks/dead-mans-switch.md)",
                url,
                DEADMAN_ALLOW_PRIVATE_ENV,
            )
        else:
            log.warning("health_digest: dead-man ping to %s failed", url, exc_info=True)


def _ping_deadman_private(url: str) -> None:
    """Direct, unguarded GET for an operator-opted-in LAN dead-man target.

    ``safe_fetch``'s SSRF guard exists to stop an *agent-supplied* URL — an
    input we do not control — from reaching a private/loopback/metadata
    address; see its module docstring. ``PRECIS_DEADMAN_PING_URL`` is the
    opposite trust case: an **operator-set env constant**, the same
    footing ``PRECIS_OPS_ALERT_TARGET`` already sits on, not attacker-
    influenced input. ``safe_fetch`` has no "trust this one URL" seam
    today, so this opt-in path — behind :data:`DEADMAN_ALLOW_PRIVATE_ENV`
    (``PRECIS_DEADMAN_ALLOW_PRIVATE=1``, dark by default) — issues a plain
    ``httpx`` GET that bypasses the pinning transport, which would
    otherwise reject a LAN/private target outright.
    """
    from precis.utils.http import require_httpx

    httpx = require_httpx()
    # Raw httpx.Client, not http_client: operator-opted-in LAN target, so the
    # pinning transport (which rejects private addresses) must not apply.
    with httpx.Client(timeout=10.0, follow_redirects=True) as client:
        client.get(url, headers={"User-Agent": "precis-mcp/health_digest"})


# ── entrypoint ───────────────────────────────────────────────────────


def run_health_digest_pass(
    store: Store, *, specs: list[ServiceSpec] | None = None
) -> BatchResult:
    """One digest eval: check → alert-sync → remediation router →
    push-policy → dead-man ping.

    ``specs`` is test-only (see :func:`_layer2_checks`). Returns
    ``BatchResult(handler="health_digest", claimed=<checks evaluated>,
    ok=<checks ok>, failed=<checks stale>)``.
    """
    checks = _evaluate_checks(store, specs=specs)

    # Condition registry (self-healing-spine Layer 2, slice 3) — declarative
    # probes evaluated on this hourly lane; their findings ride the same
    # alert-sync / router / push machinery as every other check (group
    # `condition`, source `watchdog:condition`). Lazy import: conditions.py
    # imports CheckResult from this module. Best-effort like every sibling
    # stage — a broken registry must not take the digest down with it.
    cond_findings: list[Any] = []
    try:
        from precis.workers.conditions import run_condition_checks

        cond_checks, cond_findings = run_condition_checks(store)
        checks = checks + cond_checks
    except Exception:
        log.exception("health_digest: condition registry raised")

    stale_n = sum(1 for c in checks if c.status == "stale")
    ok_n = sum(1 for c in checks if c.status == "ok")

    try:
        _store_checks_snapshot(store, checks)
    except Exception:
        log.exception("health_digest: checks snapshot write raised")

    degraded = False
    try:
        _raised, _resolved, degraded = _sync_alerts(store, checks)
    except Exception:
        log.exception("health_digest: alert sync raised")

    # The bounded heal arm (restart-once et al) — dark until
    # PRECIS_RESTART_ONCE_ENABLED=1; runs AFTER the alert sync so the
    # finding is on record before anything is bounced.
    try:
        from precis.workers.conditions import run_condition_heals

        run_condition_heals(store, cond_findings)
    except Exception:
        log.exception("health_digest: condition heal arm raised")

    routed: frozenset[tuple[str, str]] = frozenset()
    try:
        routed = _route_findings(store)
    except Exception:
        log.exception("health_digest: remediation router raised")

    try:
        _maybe_push(store, checks, degraded=degraded, routed=routed)
    except Exception:
        log.exception("health_digest: push policy raised")

    _ping_deadman()

    log.info(
        "health_digest: %d checks (%d ok, %d stale, %d unknown)",
        len(checks),
        ok_n,
        stale_n,
        len(checks) - ok_n - stale_n,
    )
    return BatchResult(
        handler="health_digest", claimed=len(checks), ok=ok_n, failed=stale_n
    )


__all__ = [
    "CHECKS_SNAPSHOT_KEY",
    "DEADMAN_ALLOW_PRIVATE_ENV",
    "DEADMAN_PING_URL_ENV",
    "HEARTBEAT_INTERVAL_HOURS",
    "LAST_PUSH_KEY",
    "CheckResult",
    "check_fingerprint",
    "health_panel",
    "run_health_digest_pass",
]
