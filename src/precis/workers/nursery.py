"""Nursery worker — the closed todo-tree-plan spec Slice 3: SQL-only
detectors over the todo tree + worker fleet, one ``kind='alert'`` per
condition (:mod:`precis.alerts`) — no LLM call, despite the plan's stale
"Nursery model = sonnet" decision; the rules are deterministic.

Todo-tree detectors (each one SQL query → finding rows):

* **orphans** — open todos with no ``meta.rotation_root`` ancestor; every
  open leaf must root under some strategic.
* **stale claims** — ``claimed-by:<x>`` held > ``STALE_CLAIM_HOURS=3``;
  age from ``ref_tags.created_at`` (same source the ingest lock TTL uses).
* **long waits** — ``waiting-for:*`` held > ``LONG_WAIT_DAYS=7``, except
  the targets in :data:`_LONG_WAIT_EXEMPT_TARGETS` (``waiting-for:reto``,
  the human's own queue — see there for why). After 60 days every live
  wait qualifies, including blocked status, parked gripes and dependency links.
* **stale halts** — a legacy or contextless ``halt:*`` tag held >
  ``STALE_HALT_DAYS=14`` on an open leaf: awaiting review, never retried.
  A ``triage:`` comment newer than the halt records the review and
  clears the finding (gr775646).
* **stuck doable** — a dispatch candidate (``dispatch.py::_candidate_parent_ids``'s
  signal: ``meta.executor``/``llm_tier``/``OPEN:executor:*``) with none of
  the doable-exclusion tags
  (:func:`precis.todo.views._doable_exclusion_clause`) and
  ``created_at`` older than ``STUCK_DOABLE_HOURS=24``. Skip the candidacy
  gate and every non-dispatchable leaf reads as stuck.
* **stalled recurrings** — a *live* recurring ref's (``meta.schedule``)
  latest *live* spawned child open longer than the schedule period;
  cancelled/terminal recs and terminal or deleted children don't stall
  (gr551962).
* **spin loops** — a ``(ref_id, source)`` emitting > ``SPIN_LOOP_EVENTS_24H``
  ``ref_events``/24h — a derived-queue worker re-claiming the same ref
  every pass. ``schedule:close`` rows (per-tick bookkeeping, gr601246)
  are excluded — they are consequences of a tick, not re-claims
  (gr614724).
* **plan-tick spins** — a planner parent minting > ``PLAN_TICK_REMINT_24H``
  ``plan_tick`` jobs/24h — succeeding each tick without converging.
* **quest-loop failing** — a ``quest_tick`` coordinator resting
  ``STATUS:failed`` > ``QUEST_LOOP_FAIL_24H`` times/24h despite the RC1
  backoff — a persistent break failing at the ceiling cadence. Re-mint-spin
  sibling of ``plan-tick-spin``.
* **orphaned coordinator** (``critical``) — a coordinator's newest loop
  rested ``STATUS:failed`` past the RC1 ceiling with nothing newer minted
  since — the zero-retry silent-outage case ``quest-loop-failing``/
  ``plan-tick-spin`` miss (both need a *repeated* re-mint to fire).
* **child-failed parked** — an open ``child-failed:*`` tag
  (:mod:`precis.utils.job_bubble`) held > ``CHILD_FAILED_PARKED_HOURS=6``;
  ``stuck-doable`` excludes tagged leaves, so this is the only surfacing
  path once auto-decompose has had its one shot. **Excludes**
  ``child-failed-final`` leaves (below).
* **child-failed-final** — count of leaves that exhausted the sweeper's
  ``unpark`` phase (:data:`precis.workers.sweeper.UNPARK_CAP`); ONE
  aggregate finding, not per-leaf.

Worker-health detectors (daemon liveness, not the todo graph) — all
``critical``, a *new* one pages once via :func:`notify_critical_alert`:

* **worker-restart** — ``(host, process)`` booting > ``WORKER_RESTART_STORM_1H``
  times/1h.
* **dead-worker** — a continuous daemon silent > ``DEAD_WORKER_SILENCE_MIN``
  while its host is otherwise alive.
* **dispatch-stall** — ``claude_inproc`` jobs queued past
  ``DISPATCH_STALL_MINUTES`` with nothing running — symptom-level, so it
  catches both a stalled and a never-started agent-profile executor,
  freezing the planner cluster-wide either way. Debounced by
  ``DISPATCH_STALL_DEBOUNCE_S``: a lane that showed life inside that
  window (a gate reconnect's nothing-running gap) doesn't page.
* **nas-denied** — a process attests EPERM reading the NAS in a fresh
  ``host_heartbeat.meta.nas_ok_by_process`` entry (web/serve/worker each
  attest themselves — Full Disk Access is per binary); one symptom per
  (host, process), naming the ``exe`` to re-grant. Rows with no attestations
  fall back to the legacy top-level ``nas_ok`` check.
* **host-dark** — freshest ``host_heartbeat`` stale past
  ``HOST_DARK_SILENCE_MIN``, for every host not explicitly retired
  (``meta.retired``; ``precis heartbeat --retire <host>``). Since
  heartbeat runs inside the per-host worker it reports on, a dead
  single-worker host's own heartbeat dies too and ``dead-worker``
  self-suppresses — a fleet-mate reports ``host-dark`` instead.
* **worker-service-down** — a configured worker service has been without a
  successful probe for ten minutes.
* **embed-lane-stalled** — >= 1 ``embed_batch`` job ``STATUS:queued`` while
  zero succeeded in :data:`EMBED_LANE_STALL_WINDOW_MIN`
  (``docs/backlog/embedder-wedge-hardening.md``) — job *outcome* tags are
  the only truthful probe; process/``/readyz`` checks pass through a wedge.
* **lane-skipping** — a job_type with >= :data:`LANE_SKIP_MIN_CANCELLED`
  ``STATUS:cancelled`` runs in :data:`LANE_SKIP_WINDOW_H` h and cancelled
  >= :data:`LANE_SKIP_RATIO` × succeeded — a handler's "clean skip" path
  (the gr179498 container gate) running as the lane's *normal* outcome,
  invisible to err/warn counts and child-failed bubbles (gr346813).
* **kind-shrinkage** (``critical``) — a ``(host, process)``'s registered-
  kind roster (``kind_provider``) lost a kind it advertised in an earlier
  boot — gr451358 (a missing wheel package silently dropped ``se`` fleet-
  wide; nothing alerted until the web 502). Complements the boot-time WARN
  escalation in :func:`precis.dispatch.boot`, which fires once per broken
  boot; this fires on every nursery pass until the roster is fixed.
  **Raises nothing today** — :data:`_NO_ALERT` suppresses it after 0/12
  true positives on its first pass (gr452084); the count is still logged.
* **unadmitted-load** (``warn``) — a fresh ``host_heartbeat`` census
  reports a process group or container over the load threshold
  (512 MiB memory or 50% CPU) with no
  admitted holder (no live ``resource_slot_holds`` local pid or named
  ``job:<id>:<pgid>`` child group, no running
  job's ``compute_handle``/``meta.container``/container ``--name``, not
  an init-managed service, and no admitted launch ancestor or
  reservation-backed ``scripts/test --bg`` receipt) for two
  consecutive beats (gr647996 S7b — the live admission check).
* **footprint-drift** (``info``) — measured usage outrunning what was
  admitted: the census's per-host ``meta.footprint_drift`` rows, and
  ``job_footprint_summary`` keys whose ``rss_p95/rss_p50`` spread exceeds
  the size-driver bound — predictor feedback for gr647996 S2.

Each finding → an ``alert`` under ``alert_source = nursery:<category>``,
deduped on ``fingerprint = "<category>:<ref_id>"`` (:mod:`precis.alerts`);
repeat sightings bump ``seen_count``, a disappeared finding auto-resolves
via ``resolve_stale_alerts``. Surfaced by the ``/alerts`` web tab, not
semantic search.
"""

from __future__ import annotations

import logging
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from precis.alerts import notify_critical_alert, raise_alert, resolve_stale_alerts
from precis.store import Store
from precis.store._secret_scope import secret_fence, viewing_public_refs
from precis.store._todo_sql import (
    _doable_exclusion_clause,
    direction_todo_sql,
    todo_root_sql,
)
from precis.store.types import TODO_BODY_KIND
from precis.todo import (
    BLOCKER_TERMINAL_STATUSES,
    TERMINAL_TODO_STATUSES,
    blocker_terminal_sql,
)
from precis.utils import handle_registry
from precis.workers._mint import JOB_TERMINAL_STATUSES
from precis.workers.failure_cause import classify_failure
from precis.workers.runner import BatchResult

log = logging.getLogger(__name__)


# Threshold knobs (hours / days). Mirrored in the skill so the
# operator can find the canonical values without reading code.
STALE_CLAIM_HOURS = 3
LONG_WAIT_DAYS = 7
STALE_BLOCKED_DAYS = 60
STALE_HALT_DAYS = 14
STUCK_DOABLE_HOURS = 24

#: A single (ref_id, source) emitting more than this many ``ref_events``
#: in 24h is almost certainly a worker spin loop — a derived-queue claim
#: re-picking the same ref every pass because a no-op / terminal-but-
#: retryable outcome never clears the claim predicate (the fetcher
#: retry-window-on-disabled-provider bug and the chase chunk-less-stub
#: loop were both ~150–1300/day per ref). A healthy ref sees a handful
#: of events a day, so 200 is comfortably above the noise floor.
SPIN_LOOP_EVENTS_24H = 200

#: A planner parent minting more than this many ``plan_tick`` jobs in 24h is
#: re-ticking without converging — the coroutine "succeeds" each pass but the
#: task never resolves (its deliverable keeps failing), so dispatch re-mints
#: forever with no resume-streak / ``child-failed`` bubble to stop it. A
#: healthy planner resolves and stops well under this; ~1 tick / 90-min lease
#: sustained across a day (≈16) is already pathological.
PLAN_TICK_REMINT_24H = 16

#: A quest whose ``quest_tick`` coordinator loop has rested ``STATUS:failed``
#: more than this many times in 24h is stuck on a persistent break — the
#: reconciler's RC1 backoff throttles the re-mint to a 30 min → 6 h
#: cadence, so a quest still crossing this threshold is failing at (or near) the
#: ceiling and needs a human. A healthy quest loop rests ``succeeded`` (dry /
#: punt), never ``failed``; a couple of transient failures in a day is
#: tolerable, so 3 keeps it above the noise while catching the standing break.
QUEST_LOOP_FAIL_24H = 3

#: An **active** coordinator (an active quest's ``quest_tick`` loop, or a
#: planner parent's ``plan_tick`` loop) whose *newest* coordinator job rests
#: terminal ``STATUS:failed`` for longer than this, with nothing newer minted
#: since, is dark — not spinning (``quest-loop-failing`` / ``plan-tick-spin``
#: need repeated re-mints to fire), just silent. That's the blind spot the
#: 2026-07-26→30 incident exposed: the agent-host worker-agent daemon died, so
#: the reconciler that re-mints coordinator loops never ran at all — one
#: failed row, zero retry attempts, invisible to every count-based detector.
#: Sized to the quest lane's RC1 backoff ceiling (``quest/loop.py``'s
#: ``_DEFAULT_FAIL_BACKOFF_MAX_S`` = 6h): a healthy reconciler always re-mints
#: within that window, so a coordinator still dark past it means the
#: reconciler itself isn't running, not merely backing off.
ORPHANED_COORDINATOR_STALE_HOURS = 6

#: A todo carrying an open ``child-failed:<job_id>`` tag longer than this is
#: parked behind a failure bubble with nothing acting on it. ``stuck-doable``
#: excludes anything with an open tag by construction, so without this
#: detector such a parent is invisible on ``/alerts`` — the blind spot
#: gripe 168886 was filed for. Short relative to ``STALE_CLAIM_HOURS`` /
#: ``LONG_WAIT_DAYS``: the executor's auto-decompose guardrail (tier 2)
#: resolves the common case (a resumable-exhaustion streak) within one
#: tick, so a parent still parked past a few hours is either a hard
#: crash/infra failure or a repeat streak-exhaustion post-decompose —
#: both need a human, promptly.
CHILD_FAILED_PARKED_HOURS = 6

#: A daemon relaunching more than this many times in an hour is in a
#: restart storm — abnormal churn, whatever the cause. The motivating
#: incident was macOS jetsam culling the agent worker ~50-200x/day under
#: memory pressure, orphaning every in-flight plan_tick — invisible for 1.5
#: days because nothing watched daemon health. But a *deploy* storm trips it
#: too (a burst of `/go` ship+deploys each bounce every worker), so the
#: alert can't assert the cause from the count alone — it hedges (see
#: :func:`_restart_storm_detail`). A healthy daemon boots once and runs;
#: even a busy deploy day is a handful of bounces.
WORKER_RESTART_STORM_1H = 8

#: A *continuously-running* daemon silent (no ``worker_logs`` row) for longer
#: than this is dead or wedged — a healthy worker logs every loop iteration
#: (~2s idle cadence) and the DB handler flushes at least every 5s, so a
#: multi-minute gap while the host is otherwise alive means the process died.
DEAD_WORKER_SILENCE_MIN = 10

#: The ``worker_logs.process`` values that run as long-lived loops and so must
#: never fall silent while their host is up. Periodic one-shots (cron-tick,
#: dream) are excluded — their silence between runs is normal, not a fault.
#:
#: ``precis-worker-agent`` was retired 2026-08-04 when the fleet consolidated
#: onto a single ``--profile all`` worker per host (the agent profile folded
#: into ``precis-worker``, and ``com.precis.worker-agent.plist`` was removed).
#: It must NOT stay listed: a decommissioned daemon can never log again, so it
#: matched the dead-worker predicate forever and pinned two false *critical*
#: alerts (the agent host + the GPU node) for the full
#: :data:`DEAD_WORKER_LOOKBACK_DAYS` window — noise that buried the real
#: cast/recurring stalls underneath it.
WORKER_CONTINUOUS_PROCESSES = ("precis-worker",)

#: How far back ``dead-worker`` will still consider a (host, process) it once
#: saw. It exists only to stop a *decommissioned* daemon alarming forever — but
#: set to 24h it became the blind spot behind a 4-day silent agent-worker outage
#: (gr176223): once a critical daemon had been dead > 24h its last log row aged
#: out of the window, the finding vanished, and ``resolve_stale_alerts``
#: AUTO-RESOLVED the critical alert — so a still-broken worker read as *fixed*
#: after day one. Widened to match the ``worker_logs`` retention the sweeper
#: keeps (30d): a silent critical daemon stays flagged for as long as we retain
#: any evidence it ran, then natural log pruning (not an arbitrary floor) drops
#: a genuinely-gone one. A real outage never self-silences inside this window.
DEAD_WORKER_LOOKBACK_DAYS = 30

#: A host's freshest ``host_heartbeat`` row older than this is dark — gr186752
#: (`me691477` Layer 2). Slightly wider than
#: ``DEAD_WORKER_SILENCE_MIN`` (10 vs the daemon-level 10) since a host-level
#: verdict should not trip on the same jitter a single-daemon check would;
#: kept equal for now (no observed need to separate them) but named
#: independently so they can diverge later without coupling the two detectors.
HOST_DARK_SILENCE_MIN = 10

#: A ``claude_inproc`` job (plan_tick / fix_gripe / news / briefing) sitting
#: ``STATUS:queued`` longer than this while **nothing** is running is a stalled
#: planner: minting is cluster-wide but *execution* is agent-profile-only
#: (the agent host), so a jetsam-cull / OAuth-401 / never-started agent worker
#: freezes every minted job with no bubble — the 2026-07 "45 min dark"
#: incident (gripe 55748). A healthy executor claims within a worker loop
#: (~seconds), so a multi-minute queued age with zero live claims means the
#: single executor is gone. Complements ``dead-worker`` (process silence):
#: this is symptom-level (work not flowing) and so also catches an agent
#: worker that never started — which has no log rows for dead-worker to age.
DISPATCH_STALL_MINUTES = 15

#: Debounce for ``dispatch-stall`` (gr536350): the executor's claude-gate
#: reconnects take ~7s, and between the last job finishing and the next
#: claim the lane shows old queued work + zero live leases — on one pass
#: indistinguishable from a dead executor (4 self-resolving criticals in
#: ~4h on 2026-10-29). A lane that showed *any* life inside this window —
#: an executor-side status stamp, or a ``running`` row's ``lease_until``
#: lapsing only now — is mid-reconnect, not dead. ~9x the observed gap.
DISPATCH_STALL_DEBOUNCE_S = 60

#: A window with at least one ``embed_batch`` job ``STATUS:queued`` and
#: zero ``STATUS:succeeded`` transitions is a stalled embed lane —
#: ``embedder-wedge-hardening.md``. ``embed_batch`` jobs are bounded
#: (minutes each, not hours), so a healthy lane drains a queued backlog
#: well inside an hour; this is a job-outcome probe, deliberately
#: independent of the embedder process's own ``/readyz`` (which the
#: motivating 2026-08-08→10 wedge proved can lie — HF-Hub-dial hangs read
#: as "alive" for stretches while nothing was actually completing).
EMBED_LANE_STALL_WINDOW_MIN = 60

#: How close two ``kind_provider`` rows' ``last_seen`` must be to count as
#: the same boot for :func:`_detect_kind_shrinkage` — every kind a process
#: registers is upserted in one ``executemany`` transaction
#: (:func:`precis.store._kinds_ops.upsert_kind_providers`), so same-boot
#: rows land within low single-digit seconds of each other. 2 minutes is
#: generous headroom for a slow boot without risking folding two
#: genuinely separate (fast, back-to-back) boots into one "roster".
KIND_ROSTER_BOOT_SLOP_MIN = 2

#: How far back a stale ``kind_provider`` row still counts as "the prior
#: boot's roster" for :func:`_detect_kind_shrinkage`. Mirrors
#: :data:`DEAD_WORKER_LOOKBACK_DAYS`, but with a caveat it doesn't have:
#: ``kind_provider`` rows are
#: never pruned (no retention job touches the table), so a kind still
#: missing after this many days ages out of the comparison and the
#: alert self-resolves as if fixed — the exact gr176223 trap, just with
#: no natural retention floor to bound it against. Accepted for now
#: (a regression this stale has had a month of restarts to get noticed
#: some other way); widen if a genuinely-persistent case is caught only
#: because someone happened to look past 30 days.
KIND_ROSTER_LOOKBACK_DAYS = 30

#: ``lane-skipping``: a job_type whose runs are mostly ``STATUS:cancelled``
#: (a handler's deliberate "clean skip" — e.g. the gr179498 container gate)
#: is a lane that is DOWN while looking clean — cancelled is not failed, so
#: no err/warn count, no ``child-failed`` bubble, and the doctor read
#: the agent host's 8-day 90% diagnose_gripe skip rate as "no actual failures"
#: (gr346813). Fire per job_type when, over the window, at least
#: :data:`LANE_SKIP_MIN_CANCELLED` runs were cancelled and cancelled
#: outnumber succeeded by :data:`LANE_SKIP_RATIO`×.
LANE_SKIP_WINDOW_H = 24
LANE_SKIP_MIN_CANCELLED = 10
LANE_SKIP_RATIO = 5

#: Per-category alert severity (drives sort + colour on the /alerts
#: tab, and — for ``critical`` — a one-shot Discord push via
#: :func:`notify_critical_alert`). Spin loops and stuck claims/recurrings
#: burn resources or block progress → ``warn``; orphans / long-waits /
#: stuck-doable are hygiene nudges → ``info`` (``orphan`` keeps its entry
#: here for the day it is re-armed, but :data:`_NO_ALERT` means it raises
#: nothing today). The worker-health detectors
#: plus ``orphaned-coordinator`` are ``critical`` — a dead/thrashing worker,
#: or a coordinator loop nothing is re-minting, is an outage (the planner or
#: a quest stalls silently), not drift.
_SEVERITY: dict[str, str] = {
    "spin-loop": "warn",
    "plan-tick-spin": "warn",
    "quest-loop-failing": "warn",
    "orphan": "info",
    "stale-claim": "warn",
    "long-wait": "info",
    "stale-halt": "info",
    "stuck-doable": "info",
    "child-failed-parked": "warn",
    "child-failed-final": "warn",
    "stalled-recurring": "warn",
    "worker-restart": "critical",
    "dead-worker": "critical",
    "dispatch-stall": "critical",
    "orphaned-coordinator": "critical",
    "nas-denied": "critical",
    "host-dark": "critical",
    "embed-lane-stalled": "critical",
    "worker-service-down": "critical",
    "lane-skipping": "warn",
    "kind-shrinkage": "critical",
    # gr647996 S7b: unadmitted load is a capacity-accounting gap (the
    # gr601479 class), not an outage — warn, not a page, until S5 drains
    # the legitimately-unadmitted set (every gate run flags before it).
    "unadmitted-load": "warn",
    # Predictor feedback (measured-vs-admitted drift, size-driver misses)
    # — an observation, not a fire.
    "footprint-drift": "info",
}


#: Categories whose detector still runs but whose findings no longer raise
#: an alert. **Reto's call, 2026-09-18: retire the orphans.** 50 of the 55
#: open alerts that morning were ``[orphan]`` — hand-fetch this paper, cite
#: that draft — and they drowned the four real machine conditions. An
#: orphan todo is project backlog: it already lives in the todo queue, which
#: is where it is actually read, so re-publishing it as an alert adds a
#: channel without adding a reader. The detector is deliberately kept (the
#: count is still logged per pass), so re-arming is one line and no query is
#: lost. A suppressed category still runs its resolve sweep with an empty
#: live set, which is what clears the pile already open.
#: ``kind-shrinkage`` joins it 2026-09-26, the day after it shipped:
#: its first nursery pass minted 12 ``critical`` alerts and **none of the
#: 12 was real** (gr452084 — six compared a process against its own
#: roster from 42-62 days earlier because the lookback is anchored to
#: ``max(last_seen)`` rather than ``now()``, five named the deliberately
#: retired ``nm`` kind, four named the ``PRECIS_ROOT``-gated
#: ``markdown``/``plaintext``/``tex``). Suppression is the right verb
#: rather than dismissing those 12 by hand: :func:`precis.alerts.raise_alert`
#: dedups on ``resolved_at IS NULL AND retired_at IS NULL``, so resolving
#: or deleting a row lets the next pass INSERT a fresh one with
#: ``is_new=True`` and re-page it. Suppressed, the resolve sweep runs with
#: an empty live set and all 12 clear on the first pass. Re-arm when
#: gr452084's three defects are fixed — the detector keeps running and
#: logging its count meanwhile, so nothing is lost.
#: Max finding titles named on a muted category's log line.
_NO_ALERT_LOG_NAMES = 10

_NO_ALERT: frozenset[str] = frozenset({"orphan", "kind-shrinkage"})


@dataclass(frozen=True, slots=True)
class Symptom:
    """One nursery hit.

    ``ref_id`` + ``category`` is the dedup key for the graph detectors
    (each finding is a specific todo/job ref). The worker-health detectors
    are not ref-scoped — they set ``ref_id=None`` and supply an explicit
    ``fingerprint_key`` (e.g. ``"worker-restart:<agent-host>:precis-worker-agent"``)
    so dedup / auto-resolve still work per (host, process).

    ``total`` is the category's true pre-``LIMIT`` count (a window-function
    read, same value on every ``Symptom`` of that pass) for the handful of
    ``LIMIT 50``-capped detectors that compute it; ``None`` for every other
    detector.
    """

    category: str
    ref_id: int | None
    title: str
    detail: str  # one-line human summary for the alert
    fingerprint_key: str | None = None
    total: int | None = None


#: Seconds between ``kind-shrinkage`` roster scans per store instance
#: (gr575088): the detector diffs ``kind_provider`` rows per host — four
#: scans of a ~550-row table on every nursery pass, ~45k seq scans in the
#: db-thrash window — while kind rosters drift at boot/deploy cadence.
#: Keyed by store so a fresh ``Store`` (each worker process, each test)
#: always scans on its first pass; the interval throttles repeat passes.
_KIND_ROSTER_INTERVAL_S = 900.0
_kind_roster_checked: weakref.WeakKeyDictionary[Store, float] = (
    weakref.WeakKeyDictionary()
)


def _kind_roster_due(store: Store) -> bool:
    """True when this store's ``kind-shrinkage`` scan is due again.

    Skipping the whole category — detection *and* the resolve sweep — is
    deliberate: a detector that didn't run can't tell a stale alert from
    a live one, so a throttled pass leaves open alerts untouched (they
    drain on the next due pass).
    """
    now = time.monotonic()
    # A store never seen is always due: monotonic() counts from boot, so a
    # 0.0 default would throttle a first pass on a host up under 15 min
    # (fresh CI runners — the r295 gate red).
    last = _kind_roster_checked.get(store)
    if last is not None and now - last < _KIND_ROSTER_INTERVAL_S:
        return False
    _kind_roster_checked[store] = now
    return True


#: Detectors in catalogue order, each paired with its category. The
#: category is both the alert sub-source (``nursery:<category>``) and
#: the dedup-fingerprint prefix. Detectors with display quotas apply their own limits.
_DETECTORS: tuple[tuple[str, Callable[[Store], list[Symptom]]], ...] = (
    ("spin-loop", lambda s: _detect_spin_loops(s)),
    ("plan-tick-spin", lambda s: _detect_plan_tick_spins(s)),
    ("quest-loop-failing", lambda s: _detect_quest_loop_failures(s)),
    ("orphaned-coordinator", lambda s: _detect_orphaned_coordinator(s)),
    ("orphan", lambda s: _detect_orphans(s)),
    ("stale-claim", lambda s: _detect_stale_claims(s)),
    ("long-wait", lambda s: _detect_long_waits(s)),
    ("stale-halt", lambda s: _detect_stale_halts(s)),
    ("stuck-doable", lambda s: _detect_stuck_doable(s)),
    ("child-failed-parked", lambda s: _detect_child_failed_parked(s)),
    ("child-failed-final", lambda s: _detect_child_failed_final(s)),
    ("stalled-recurring", lambda s: _detect_stalled_recurrings(s)),
    ("worker-restart", lambda s: _detect_worker_restart_storms(s)),
    ("dead-worker", lambda s: _detect_dead_workers(s)),
    ("nas-denied", lambda s: _detect_nas_denied(s)),
    ("host-dark", lambda s: _detect_host_dark(s)),
    ("unattributed-claimant", lambda s: _detect_unattributed_claimants(s)),
    ("dispatch-stall", lambda s: _detect_dispatch_stalls(s)),
    ("embed-lane-stalled", lambda s: _detect_embed_lane_stalled(s)),
    ("worker-service-down", lambda s: _detect_worker_services_down(s)),
    ("lane-skipping", lambda s: _detect_lane_skipping(s)),
    ("kind-shrinkage", lambda s: _detect_kind_shrinkage(s)),
    ("unadmitted-load", lambda s: _detect_unadmitted_load(s)),
    ("footprint-drift", lambda s: _detect_footprint_drift(s)),
)


def run_nursery_pass(store: Store, *, limit: int = 50) -> BatchResult:
    """Detect; raise/refresh an alert per finding; auto-resolve cleared.

    Counters in the returned ``BatchResult``:

    * ``claimed`` = number of findings surfaced this pass (raised or
      refreshed alerts)
    * ``ok`` = number of alerts auto-resolved this pass (conditions
      that cleared)
    * ``failed`` = 0 (no failure mode in the SQL detectors)

    Per detector: raise an ``alert`` for every current finding (deduped
    on ``"<category>:<ref_id>"`` so a repeat just bumps ``seen_count``),
    then resolve any open alert of that source whose fingerprint is no
    longer present. Empty findings still run the resolve sweep, so a
    fixed problem disappears from the open list on the next pass. A
    category in :data:`_NO_ALERT` is detected and logged but never raised,
    and its resolve sweep runs against an empty live set.
    """
    raised = 0
    resolved = 0
    for category, detect in _DETECTORS:
        if category == "kind-shrinkage" and not _kind_roster_due(store):
            continue
        source = f"nursery:{category}"
        severity = _SEVERITY.get(category, "warn")
        findings = detect(store)
        surfaced = len(findings)
        if category in _NO_ALERT:
            # Detection stays; the alert goes (:data:`_NO_ALERT`). The empty
            # live set makes the resolve sweep clear whatever this source
            # already has open, so the existing pile drains itself on the
            # next pass rather than needing a hand-written row edit.
            if surfaced:
                # Names, bounded: one pass's log must be enough to decide
                # whether to re-arm (gr452084); a bare count was not.
                shown = "; ".join(f.title for f in findings[:_NO_ALERT_LOG_NAMES])
                more = surfaced - _NO_ALERT_LOG_NAMES
                log.info(
                    "nursery: %d %s finding(s) detected, not alerted: %s%s",
                    surfaced,
                    category,
                    shown,
                    f" (+{more} more)" if more > 0 else "",
                )
            resolved += resolve_stale_alerts(store, source=source, live_fingerprints=[])
            continue
        live: list[str] = []
        for f in findings:
            fp = f.fingerprint_key or f"{f.category}:{f.ref_id}"
            live.append(fp)
            title = f"[{f.category}] {f.title}"
            detail = f.detail
            extra_meta: dict[str, Any] | None = None
            if f.total is not None:
                if f.total > surfaced:
                    detail += f" · showing oldest {surfaced} of {f.total}"
                extra_meta = {"total": f.total}
            _ref_id, is_new = raise_alert(
                store,
                source=source,
                fingerprint=fp,
                title=title,
                detail=detail,
                severity=severity,
                subject_ref_id=f.ref_id,
                extra_meta=extra_meta,
            )
            # A *new* critical condition pages once (dead / thrashing
            # worker → planner stall). Bumps of an already-open alert
            # don't re-push, so a standing outage doesn't spam.
            if is_new and severity == "critical":
                notify_critical_alert(store, title, detail, fingerprint=fp)
        raised += len(findings)
        resolved += resolve_stale_alerts(store, source=source, live_fingerprints=live)
    if raised or resolved:
        log.info("nursery: %d alerts raised/refreshed, %d resolved", raised, resolved)
    return BatchResult(handler="nursery", claimed=raised, ok=resolved, failed=0)


# ── orphans ────────────────────────────────────────────────────────


def _detect_orphans(store: Store) -> list[Symptom]:
    """Open todos whose ancestor chain has no ``meta.rotation_root`` root.

    Walks ``parent_id`` to the topmost ancestor. If that ancestor
    doesn't carry ``meta.rotation_root=true``, the todo is an orphan.
    Recurring subtrees are excluded — they're scheduled work, not
    strategic work, and the plan explicitly carves them out of the
    strategic invariant. A subtree is "recurring" when its root either
    carries ``meta.schedule`` directly, or is a builtin structural
    anchor (``meta.builtin`` set — e.g. the seeded Watches umbrella,
    which is itself a schedule-less folder that every individual
    recurring parents under).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            WITH RECURSIVE walk(ref_id, parent_id, root_id) AS (
                SELECT ref_id, parent_id, ref_id
                  FROM refs
                 WHERE kind = 'todo' AND retired_at IS NULL
                UNION ALL
                SELECT w.ref_id, r.parent_id, r.ref_id
                  FROM walk w
                  JOIN refs r ON r.ref_id = w.parent_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
            ),
            roots AS (
                -- folder placement roles: the root is the topmost *todo* — a folder
                -- parent above it is placement, not tree membership.
                SELECT DISTINCT ON (w.ref_id) w.ref_id AS leaf_id,
                       w.root_id,
                       COALESCE((r.meta->>'rotation_root')::boolean, false) AS root_is_strategic,
                       ((r.meta ? 'schedule') OR (r.meta->>'builtin') IS NOT NULL)
                         AS root_is_recurring
                  FROM walk w
                  JOIN refs r ON r.ref_id = w.root_id
                 WHERE {todo_root_sql("r")}
                 ORDER BY w.ref_id, w.root_id
            )
            SELECT r.ref_id, r.title, COUNT(*) OVER () AS total_count
              FROM refs r
              JOIN roots rt ON rt.leaf_id = r.ref_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rtg JOIN tags t ON t.tag_id = rtg.tag_id
                       WHERE rtg.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
               -- Root is not strategic
               AND NOT rt.root_is_strategic
               -- And not in a recurring subtree (root is not recurring either)
               AND NOT rt.root_is_recurring
               -- Rotation fence (retire-dossier): direction todos are a
               -- quest's attempt tree, not work — never orphans.
               AND NOT {direction_todo_sql("r")}
               -- Backlog-spec placeholders (quest-rollup.md) mark where a
               -- spec lives under its quest; not strategic work.
               AND NOT EXISTS (
                     SELECT 1 FROM ref_tags rtg JOIN tags t ON t.tag_id = rtg.tag_id
                      WHERE rtg.ref_id = rt.root_id AND t.namespace = 'OPEN'
                        AND t.value = 'backlog-spec')
             ORDER BY r.ref_id
             LIMIT 50
            """,
            (sorted(TERMINAL_TODO_STATUSES),),
        ).fetchall()
    return [
        Symptom(
            category="orphan",
            ref_id=int(r[0]),
            title=_first_line(r[1]),
            detail=(
                "open todo with no strategic ancestor — root needs "
                "``meta.rotation_root=true`` or this leaf needs to be "
                "re-parented under one"
            ),
            total=int(r[-1]),
        )
        for r in rows
    ]


# ── stale claims ──────────────────────────────────────────────────


def _detect_stale_claims(store: Store) -> list[Symptom]:
    """Leaves with ``claimed-by:<x>`` older than ``STALE_CLAIM_HOURS``.

    The claim's age is ``ref_tags.created_at`` on the open tag row.
    A claim older than the threshold without a STATUS change probably
    means the worker died mid-task (process crash, network split, OOM)
    — the leaf is stuck under a phantom claim.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.title, t.value AS claim, rt.created_at
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND t.value LIKE 'claimed-by:%%'
               AND rt.created_at < now() - %s::interval
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
               -- Rotation fence (retire-dossier): direction todos are a
               -- quest's attempt tree, not work — never claimed.
               AND NOT """
            + direction_todo_sql("r")
            + """
             ORDER BY r.ref_id
             LIMIT 50
            """,
            (f"{STALE_CLAIM_HOURS} hours", sorted(TERMINAL_TODO_STATUSES)),
        ).fetchall()
    out: list[Symptom] = []
    for r in rows:
        claim = str(r[2])
        hours = _hours_since(r[3])
        out.append(
            Symptom(
                category="stale-claim",
                ref_id=int(r[0]),
                title=_first_line(r[1]),
                detail=(
                    f"claimed {hours:.0f}h ago by {claim.removeprefix('claimed-by:')}; "
                    f"if the worker died mid-task, release the claim or "
                    f"mark STATUS:auto-timeout"
                ),
            )
        )
    return out


# ── long waits ────────────────────────────────────────────────────


#: ``waiting-for:`` targets whose long wait is deliberately NOT an alert.
#: ``reto`` is the human's own decision queue: those rows are already read
#: on ``/asks`` and restated in every doctor report, so re-publishing each
#: one as an alert at day 7 adds a channel without adding a reader — the
#: same argument that suppressed ``orphan`` in :data:`_NO_ALERT`. It also
#: closed a loop: the doctor reads its own asks' long-wait alerts and files
#: a *fresh* ask to dismiss them (td451912, 2026-09-26), so the channel fed
#: itself. With 161 asks open on 2026-09-26 the day-7 rollover was due to
#: mint ~20 alerts a day for the following week. A wait on a machine
#: dependency — a slow API, an ingest that takes weeks — is still a real
#: condition and still alerts.
_LONG_WAIT_EXEMPT_TARGETS: frozenset[str] = frozenset({"waiting-for:reto"})


#: Long-wait action for a ``session-handoff`` todo (gr658672): no expiry
#: rule exists, so the nag is the trigger for an agent to audit the items.
_HANDOFF_LONG_WAIT_ACTION = (
    "; session handoff: check each item it lists. All done or closed -> "
    "close it with an `answer:` comment saying so. Some still open -> "
    "re-file only those as fresh todos on the queue, then close this handoff"
)


def _detect_long_waits(store: Store) -> list[Symptom]:
    """Surface aged waits with one finding per ref.

    The seven-day nudge is for ordinary todo wait tags. The sixty-day
    backstop covers live dependencies, blocked or parked statuses and
    wait tags, including the human decision queue. Its results bypass the
    short-wait quota so unresolved older items cannot crowd it out.
    """
    with viewing_public_refs(), store.pool.connection() as conn:
        rows = conn.execute(
            f"""
            WITH wait_tags AS (
                SELECT rt.ref_id, t.value AS wait, rt.created_at AS since,
                       %(stale_days)s AS threshold
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE ((t.namespace = 'OPEN' AND t.value LIKE 'waiting-for:%%')
                        OR (t.namespace = 'STATUS' AND t.value IN ('blocked', 'parked')))
                   AND rt.created_at < now() - %(stale_age)s::interval
                UNION ALL
                SELECT r.ref_id, t.value, rt.created_at, %(wait_days)s
                  FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                  JOIN refs r ON r.ref_id = rt.ref_id
                 WHERE r.kind = 'todo'
                   AND t.namespace = 'OPEN' AND t.value LIKE 'waiting-for:%%'
                   AND t.value <> ALL(%(exempt)s::text[])
                   AND rt.created_at < now() - %(wait_age)s::interval
                   AND NOT {direction_todo_sql("r")}
            ),
            old_links AS (
                SELECT src_ref_id AS waiter, dst_ref_id AS blocker, created_at
                  FROM links WHERE relation = 'blocked-by'
                   AND created_at < now() - %(stale_age)s::interval
                UNION ALL
                SELECT dst_ref_id, src_ref_id, created_at
                  FROM links WHERE relation = 'blocks'
                   AND created_at < now() - %(stale_age)s::interval
            ),
            waits AS (
                SELECT ref_id, wait, since, threshold FROM wait_tags
                UNION ALL
                SELECT l.waiter, 'dependency', l.created_at, %(stale_days)s
                  FROM old_links l JOIN refs b ON b.ref_id = l.blocker
                 WHERE b.retired_at IS NULL
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS'
                          AND t.value = ANY(%(terminal)s)
                   )
            ),
            oldest AS (
                SELECT DISTINCT ON (ref_id) ref_id, wait, since, threshold
                  FROM waits ORDER BY ref_id, since, threshold DESC, wait
            ),
            active AS (
                SELECT w.*
                  FROM oldest w JOIN refs r ON r.ref_id = w.ref_id
                 WHERE r.retired_at IS NULL
                   AND {secret_fence("r", path="nursery_long_wait")}
                   AND NOT EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS'
                          AND t.value = ANY(%(terminal)s)
                   )
            ),
            surfaced AS (
                SELECT * FROM active WHERE threshold = %(stale_days)s
                UNION ALL
                (SELECT * FROM active WHERE threshold = %(wait_days)s
                  ORDER BY ref_id LIMIT 50)
            )
            SELECT r.ref_id, r.title, w.wait, w.since,
                   (SELECT c.text FROM chunks c
                     WHERE c.ref_id = r.ref_id
                       AND c.chunk_kind = %(body_kind)s
                       AND c.retired_at IS NULL
                     ORDER BY c.ord LIMIT 1) AS body,
                   EXISTS (SELECT 1 FROM ref_tags ht JOIN tags h ON h.tag_id = ht.tag_id
                            WHERE ht.ref_id = r.ref_id
                              AND h.value = 'session-handoff') AS is_handoff,
                   r.kind, w.threshold
              FROM surfaced w JOIN refs r ON r.ref_id = w.ref_id
             ORDER BY w.threshold DESC, r.ref_id
            """,
            {
                "exempt": sorted(_LONG_WAIT_EXEMPT_TARGETS),
                "wait_age": f"{LONG_WAIT_DAYS} days",
                "wait_days": LONG_WAIT_DAYS,
                "stale_age": f"{STALE_BLOCKED_DAYS} days",
                "stale_days": STALE_BLOCKED_DAYS,
                "terminal": sorted(BLOCKER_TERMINAL_STATUSES),
                "body_kind": TODO_BODY_KIND,
            },
        ).fetchall()
    out: list[Symptom] = []
    for r in rows:
        wait = str(r[2])
        days = _days_since(r[3])
        handle = handle_registry.try_format(r[6], int(r[0])) or f"{r[6]}:{r[0]}"
        if wait.startswith("waiting-for:"):
            reason = f"waiting {days:.0f}d on {wait.removeprefix('waiting-for:')}"
        elif wait == "dependency":
            reason = f"blocked on a live dependency for {days:.0f}d"
        else:
            reason = f"marked {wait} for {days:.0f}d"
        detail = f"{handle} {reason} since {r[3]:%Y-%m-%d} UTC (threshold {r[7]}d)"
        if r[4]:
            detail += f"; {_first_line(str(r[4]))!r}"
        if r[5]:
            detail += _HANDOFF_LONG_WAIT_ACTION
        else:
            detail += (
                "; decide: chase the dependency, extend the wait, or close the item"
            )
        out.append(
            Symptom(
                category="long-wait",
                ref_id=int(r[0]),
                title=_first_line(r[1]),
                detail=detail,
            )
        )
    return out


def _detect_stale_halts(store: Store) -> list[Symptom]:
    """Surface old legacy or contextless halts without retrying them.

    Completed job children are the history of the halt, not evidence that
    a todo is still decomposed. Only live todo children exclude a leaf.

    The alert asks for a review, so a recorded review clears it: a
    ``triage:`` comment newer than the todo's newest halt tag ends the
    finding (gr775646 — reviewed-but-kept halts re-fired every pass,
    ~940 sightings, drowning the ones still awaiting a reader).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.title, min(rt.created_at),
                   string_agg(DISTINCT t.value, ', ' ORDER BY t.value)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND (t.value = 'halt' OR t.value LIKE 'halt:%%')
               AND rt.created_at < now() - %(age)s::interval
               AND (t.value = 'halt:agent-declared'
                    OR jsonb_typeof(r.meta->'halt') IS DISTINCT FROM 'object')
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags st JOIN tags status ON status.tag_id = st.tag_id
                    WHERE st.ref_id = r.ref_id AND status.namespace = 'STATUS'
                      AND status.value = ANY(%(terminal)s)
               )
               AND NOT EXISTS (
                   SELECT 1 FROM refs child
                    WHERE child.parent_id = r.ref_id AND child.kind = 'todo'
                      AND child.retired_at IS NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM ref_tags cst
                            JOIN tags cs ON cs.tag_id = cst.tag_id
                           WHERE cst.ref_id = child.ref_id AND cs.namespace = 'STATUS'
                             AND cs.value = ANY(%(terminal)s)
                      )
               )
               AND NOT EXISTS (
                   SELECT 1 FROM chunks rev
                    WHERE rev.ref_id = r.ref_id
                      AND rev.chunk_kind = 'todo_comment'
                      AND rev.retired_at IS NULL
                      AND rev.text LIKE 'triage:%%'
                      AND rev.created_at > (
                          SELECT max(ht.created_at)
                            FROM ref_tags ht
                            JOIN tags h ON h.tag_id = ht.tag_id
                           WHERE ht.ref_id = r.ref_id
                             AND h.namespace = 'OPEN'
                             AND (h.value = 'halt' OR h.value LIKE 'halt:%%')
                      )
               )
               AND NOT """
            + direction_todo_sql("r")
            + """
             GROUP BY r.ref_id, r.title
             ORDER BY min(rt.created_at), r.ref_id
             LIMIT 50
            """,
            {
                "age": f"{STALE_HALT_DAYS} days",
                "terminal": sorted(TERMINAL_TODO_STATUSES),
            },
        ).fetchall()
    return [
        Symptom(
            category="stale-halt",
            ref_id=int(row[0]),
            title=_first_line(row[1]),
            detail=(
                f"{handle_registry.format_handle('todo', int(row[0]))} halted "
                f"{_days_since(row[2]):.0f}d since {row[2]:%Y-%m-%d} UTC "
                f"({row[3]}); review the prior tick before resuming — "
                f"a triage: comment newer than the halt records the review "
                f"and clears this alert"
            ),
        )
        for row in rows
    ]


# ── stuck doable ──────────────────────────────────────────────────


def _detect_stuck_doable(store: Store) -> list[Symptom]:
    """Open leaves that are genuine dispatch *candidates*, with no claim,
    no wait, created >24h ago.

    Two gates keep this from over-firing (gripe 204308 — a live
    firing decomposed as ~100% false positives against these two
    exact gaps):

    * **Candidacy gate** — mirrors the very first eligibility check
      in ``dispatch.py::_candidate_parent_ids``: no
      ``meta.executor`` / ``meta.llm_tier`` / ``OPEN:executor:*``
      auto-run signal means dispatch would never touch this leaf
      regardless of anything else — it isn't "stuck", it was never
      doable to begin with (the ``OPEN:ephemeral`` autocatpath
      compute-lane internals from the audit were exactly this: no
      run signal of their own, dispatch only ever mints their child
      job). This mirrors dispatch.py rather than importing it — the
      two must move together if the candidacy signal's shape ever
      changes.
    * **Exclusion-registry gate** — reuses
      :func:`precis.todo.views._doable_exclusion_clause`
      (the same "robot stay away" registry the doable view and the
      dispatch worker share) instead of a hand-copied tag list, so a
      self-halted leaf (``OPEN:halt`` / ``OPEN:halt:*``) or one
      already parked behind ``child-failed:*`` reads as
      working-as-designed rather than stuck. ``claimed-by:*`` is
      checked alongside it but isn't part of the shared registry — a
      fresh claim is legitimate in-progress work, not a "robot stay
      away" marker, and a *stale* one already has its own detector
      (:func:`_detect_stale_claims`).

    What's left after both gates are leaves the doable rotation
    *could* be picking but isn't. Causes are usually: PRIO 10 buried
    by louder strategics, a paused ancestor the operator forgot
    about, or a tag mistake. The digest can't diagnose; it just
    surfaces the existence so the operator notices.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT r.ref_id, r.title, r.created_at, COUNT(*) OVER () AS total_count
              FROM refs r
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND r.created_at < now() - %s::interval
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = r.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) IN ('open', 'doing')
               -- Leaf (no children)
               AND NOT EXISTS (
                   SELECT 1 FROM refs c
                    WHERE c.parent_id = r.ref_id
                      AND c.retired_at IS NULL
               )
               -- Dispatch-candidacy gate — mirrors dispatch.py::
               -- _candidate_parent_ids' first eligibility check.
               AND (
                   r.meta ? 'executor'
                   OR r.meta ? 'llm_tier'
                   OR EXISTS (
                       SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                        WHERE rt.ref_id = r.ref_id
                          AND t.namespace = 'OPEN' AND t.value LIKE 'executor:%%'
                   )
               )
               -- Not a recurring root
               AND NOT (r.meta ? 'schedule')
               -- None of the shared doable-exclusion tags (the clause
               -- includes live claimed-by leases; an EXPIRED claim no
               -- longer shields the leaf — a dead claimer's work is
               -- exactly what this sweep should surface)
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = r.ref_id
                      AND t.namespace = 'OPEN'
                      AND """
            + _doable_exclusion_clause()
            + """
               )
               -- Not blocked
               AND NOT EXISTS (
                   SELECT 1 FROM links l JOIN refs b ON b.ref_id = l.dst_ref_id
                    WHERE l.src_ref_id = r.ref_id
                      AND l.relation = 'blocked-by'
                      AND b.retired_at IS NULL
                      AND COALESCE(
                            (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                              WHERE rt.ref_id = b.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                            'open'
                          ) NOT IN """
            + blocker_terminal_sql()
            + """
               )
               -- Rotation fence (retire-dossier): direction todos are a
               -- quest's attempt tree — never dispatch candidates.
               AND NOT """
            + direction_todo_sql("r")
            + """
             ORDER BY r.ref_id
             LIMIT 50
            """,
            (f"{STUCK_DOABLE_HOURS} hours",),
        ).fetchall()
    return [
        Symptom(
            category="stuck-doable",
            ref_id=int(r[0]),
            title=_first_line(r[1]),
            detail=(
                f"doable for {_hours_since(r[2]):.0f}h with no claim, no wait, "
                f"no blocker — check the strategic rotation or its PRIO"
            ),
            total=int(r[-1]),
        )
        for r in rows
    ]


# ── child-failed parked ────────────────────────────────────────────


def _detect_child_failed_parked(store: Store) -> list[Symptom]:
    """Todos carrying an open ``child-failed:<job_id>`` tag longer than
    ``CHILD_FAILED_PARKED_HOURS``.

    ``bubble_job_failure`` (:mod:`precis.utils.job_bubble`) tags the
    parent and pulls it out of dispatch/doable rotation on any job
    failure; nothing else automated ever clears it (except, since
    2026-08-10, the sweeper's bounded ``unpark`` phase — see
    :mod:`precis.workers.sweeper`). A parent can carry more than one
    ``child-failed:<job_id>`` tag over time (each failed child job adds
    its own), so this groups by ``ref_id`` and reports the *oldest* one —
    how long the parent has been parked overall.

    Stored job metadata, tags and the latest event supply a deterministic
    cause; peer lists cover this pass's bounded result set. No filesystem
    logs or provider calls run on this SQL watchdog's rotation.

    **Excludes ``child-failed-final`` leaves** (parked-leaf-recovery, docs/
    backlog/parked-leaf-recovery.md) — those have exhausted the unpark
    phase's bounded retries and are surfaced instead, in aggregate, by
    :func:`_detect_child_failed_final` — repeating them here too would be
    per-leaf noise for a condition the sweep will never touch again.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT sub.ref_id, sub.title, sub.tag, sub.created_at,
                   COUNT(*) OVER () AS total_count,
                   j.ref_id, j.meta,
                   ARRAY(SELECT jt.value
                           FROM ref_tags jrt JOIN tags jt ON jt.tag_id = jrt.tag_id
                          WHERE jrt.ref_id = j.ref_id),
                   (SELECT c.text FROM chunks c WHERE c.ref_id = j.ref_id
                      AND c.retired_at IS NULL AND c.chunk_kind = $$job_event$$
                    ORDER BY c.created_at DESC, c.chunk_id DESC LIMIT 1)
              FROM (
                SELECT DISTINCT ON (r.ref_id)
                       r.ref_id, r.title, t.value AS tag, rt.created_at
                  FROM refs r
                  JOIN ref_tags rt ON rt.ref_id = r.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE r.kind = 'todo' AND r.retired_at IS NULL
                   AND t.namespace = 'OPEN'
                   AND t.value LIKE 'child-failed:%%'
                   AND rt.created_at < now() - %s::interval
                   AND COALESCE(
                         (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                           WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                         'open'
                       ) <> ALL(%s)
                   AND NOT EXISTS (
                         SELECT 1 FROM ref_tags rt3 JOIN tags t3 ON t3.tag_id = rt3.tag_id
                          WHERE rt3.ref_id = r.ref_id
                            AND t3.namespace = 'OPEN'
                            AND t3.value = 'child-failed-final'
                       )
                   -- Rotation fence (retire-dossier): direction todos
                   -- are a quest's attempt tree, not work.
                   AND NOT """
            + direction_todo_sql("r")
            + """
                 ORDER BY r.ref_id, rt.created_at ASC
              ) sub
              LEFT JOIN refs j ON j.ref_id = CASE
                WHEN split_part(sub.tag, chr(58), 2) ~ '^[0-9]{1,18}$'
                THEN split_part(sub.tag, chr(58), 2)::bigint END
                AND j.kind = $$job$$ AND j.retired_at IS NULL
             ORDER BY sub.ref_id
             LIMIT 50
            """,
            (f"{CHILD_FAILED_PARKED_HOURS} hours", sorted(TERMINAL_TODO_STATUSES)),
        ).fetchall()
    out: list[Symptom] = []
    causes: list[str] = []
    for r in rows:
        cause, evidence = classify_failure(r[6] or {}, r[7], r[8])
        diagnosis = (
            f"cause: {cause} — {evidence}"
            if r[5] is not None
            else "cause: unknown (job gone)"
        )
        causes.append(cause)
        tag = str(r[2])
        hours = _hours_since(r[3])
        out.append(
            Symptom(
                category="child-failed-parked",
                ref_id=int(r[0]),
                title=_first_line(r[1]),
                detail=(
                    f"{diagnosis}\n"
                    f"parked {hours:.0f}h behind {tag} — a hard failure, a "
                    f"streak-exhaustion past its one auto-decompose attempt, "
                    f"or a decompose tick still "
                    f"queued/running behind a busy dispatch backlog; check "
                    f"the job's job_result chunk (view='result') and its "
                    f"job_event chunks on the default read "
                    f'get {{"path": "job/get", "id": "<job>"}} — view=\'log\' reads '
                    f"ref_events, not job events — the recovery verb is "
                    f'create {{"path": "job/put", "id": "<job>", "mode": "retry"}}'
                ),
                total=int(r[4]),
            )
        )
    for i, (symptom, cause) in enumerate(zip(out, causes, strict=True)):
        peers = [
            f"td{other.ref_id}"
            for other, other_cause in zip(out, causes, strict=True)
            if other.ref_id != symptom.ref_id and other_cause == cause
        ]
        if peers:
            out[i] = replace(
                symptom,
                detail=symptom.detail
                + f"\nsame cause as {len(peers)} other parked: {', '.join(peers[:5])}",
            )
    return out


def _detect_child_failed_final(store: Store) -> list[Symptom]:
    """ONE aggregate finding for every live todo carrying an open
    ``child-failed-final`` tag (parked-leaf-recovery, docs/backlog/
    parked-leaf-recovery.md) — not per-leaf, since a terminal park is a
    condition only a human can now clear (the sweeper's ``unpark`` phase
    never touches it again) and per-leaf findings would just repeat the
    same "go look" message N times. ``ref_id=None`` + an explicit
    ``fingerprint_key`` (mirrors the worker-health detectors) since this
    finding isn't scoped to any one ref. Returns ``[]`` (no alert) when
    the count is zero — the ordinary "cleared" case.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT count(*)
              FROM refs r
              JOIN ref_tags rt ON rt.ref_id = r.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE r.kind = 'todo' AND r.retired_at IS NULL
               AND t.namespace = 'OPEN'
               AND t.value = 'child-failed-final'
               AND COALESCE(
                     (SELECT t2.value FROM ref_tags rt2 JOIN tags t2 ON t2.tag_id = rt2.tag_id
                       WHERE rt2.ref_id = r.ref_id AND t2.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
            """,
            (sorted(TERMINAL_TODO_STATUSES),),
        ).fetchone()
    count = int(row[0]) if row else 0
    if count == 0:
        return []
    return [
        Symptom(
            category="child-failed-final",
            ref_id=None,
            title=f"{count} leaf/leaves stuck at child-failed-final",
            detail=(
                f"{count} todo(s) exhausted the sweeper's unpark phase "
                f"(bounded autonomous retry) and are terminally parked — "
                f"only a human unparks these now. Removing `child-failed-final` "
                f"alone does NOT work: the sweeper re-latches it while the "
                f"live `child-failed:<job_id>` tag is still there and "
                f'unpark_attempts is at the cap. Use `create {{"path": "job/put", "id": "<failed_job_id>", "mode": "retry"}}'
                f"` (clears both tags and "
                f"resets the unpark budget), or by hand in ONE call: "
                f'create {{"path": "todo/tag", "id": "<parent_id>", "remove": ["child-failed-final", "child-failed:<job_id>"]}}'
                f". See "
                f'search {{"t": "todo", "tags": ["child-failed-final"]}} for the list'
            ),
            fingerprint_key="child-failed-final:aggregate",
        )
    ]


# ── stalled recurrings ────────────────────────────────────────────

#: ``stalled-recurring``: the recurring itself must be live. A
#: ``cancelled``/done-class recurring keeps no cadence, so its last
#: spawned child is dead weight, not a stall — gr551962's alert
#: re-fired 82 times on a ``STATUS:cancelled`` recurring.
#: ``cancelled`` isn't in the todo write vocabulary
#: (:data:`precis.store.types._KIND_STATUS_VALUES`), but prod rows
#: carry it, so it is named next to
#: :data:`precis.todo.TERMINAL_TODO_STATUSES` here rather than folded
#: into it. ``retired_at IS NULL`` covers the retired/deleted cases.
_DEAD_RECURRING_STATUSES: frozenset[str] = TERMINAL_TODO_STATUSES | {"cancelled"}

#: ``stalled-recurring``: the spawned child must still be live too.
#: Spawned children are todos today, but the detector joins any child
#: kind and prod carries off-vocabulary STATUS values (a ``cancelled``
#: job child, gr551962), so "terminal" is the union of the todo and
#: job (:data:`precis.workers._mint.JOB_TERMINAL_STATUSES`)
#: vocabularies. A child that is gone entirely drops out of the JOIN
#: on its own.
_STALLED_CHILD_TERMINAL: frozenset[str] = TERMINAL_TODO_STATUSES | set(
    JOB_TERMINAL_STATUSES
)


def _detect_stalled_recurrings(store: Store) -> list[Symptom]:
    """Recurring refs (``meta.schedule`` set) whose most recent spawned
    child has been open more than ~1.5x the recurring's natural cadence.

    The Slice-4 collision-skip leaves the prior tick on the queue
    when it stalls; without nursery surfacing the operator can't
    see why ticks have stopped piling up. We approximate the
    "1.5x cadence" as: child has been open for at least 1h, or
    since the recurring's previous spawn event — whichever is
    longer. The 1h floor catches near-immediate stalls (a daily
    recurring that crashed on its first tick).

    Both ends must be live (gr551962): a recurring whose own STATUS is
    dead (:data:`_DEAD_RECURRING_STATUSES`) has no cadence left to
    stall, and a terminal or deleted child is settled, not stuck.
    Either way the finding disappears and the resolve sweep clears the
    open alert on the next pass.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT
              rec.ref_id AS rec_id,
              rec.title AS rec_title,
              child.ref_id AS child_id,
              child.title AS child_title,
              child.created_at AS child_created
              FROM refs rec
              JOIN refs child ON child.parent_id = rec.ref_id
                              AND child.retired_at IS NULL
                              AND child.meta ? 'spawned_for_tick'
             WHERE rec.kind = 'todo' AND rec.retired_at IS NULL
               AND (rec.meta ? 'schedule')
               -- The recurring itself must be live: a cancelled /
               -- done-class recurring has no cadence left to stall
               -- (gr551962 — the alert re-fired 82 times on one).
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = rec.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
               AND child.created_at < now() - interval '1 hour'
               -- The child must still be live: todo- or job-terminal
               -- STATUS values both settle it (union of both
               -- vocabularies — prod carries off-vocabulary values).
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = child.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) <> ALL(%s)
               AND child.created_at = (
                   SELECT max(c2.created_at) FROM refs c2
                    WHERE c2.parent_id = rec.ref_id
                      AND c2.retired_at IS NULL
                      AND c2.meta ? 'spawned_for_tick'
               )
             ORDER BY rec.ref_id
             LIMIT 50
            """,
            (
                sorted(_DEAD_RECURRING_STATUSES),
                sorted(_STALLED_CHILD_TERMINAL),
            ),
        ).fetchall()
    return [
        Symptom(
            category="stalled-recurring",
            ref_id=int(r[0]),
            title=_first_line(r[1]),
            detail=(
                f"recurring #{int(r[0])} stalled: last spawn "
                f"(child #{int(r[2])}) has been open "
                f"{_hours_since(r[4]):.0f}h — collision-skip will keep "
                f"new ticks from piling up; resolve or auto-timeout"
            ),
        )
        for r in rows
    ]


# ── spin loops ────────────────────────────────────────────────────


def _detect_spin_loops(store: Store) -> list[Symptom]:
    """Refs a background worker is hammering — >N events/24h, one source.

    Catches the failure mode where a derived-queue worker re-claims the
    same ref every pass because its no-op / retryable outcome never
    clears the claim predicate. The detail names the source + event +
    rate so triage starts at the worker, not the ref. ``category`` is
    ``spin-loop`` and the dedup key is ``(ref_id, source)`` collapsed
    onto the ref — a loop on the same ref from the same source is one
    finding regardless of how the count drifts pass-to-pass.

    ``schedule:close`` rows are excluded: they are per-tick lifecycle
    bookkeeping stamped once per settled tick child (gr601246), not
    re-claims — a healthy ~10-min recurring logs ~144 ``spawn`` + ~144
    ``close`` rows a day and false-fired this detector on both Watches
    ticks (gr614724). Dropping them costs nothing: a day with >200
    closes implies >200 spawns, which still alert.

    Cheap: a single grouped scan of the last 24h of ``ref_events``,
    which is GIN/btree-indexed on ``ts``. Capped at 50 like the others.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT ref_id, source,
                   (array_agg(event ORDER BY ts DESC))[1] AS last_event,
                   count(*)::int AS n
              FROM ref_events
             WHERE ts > now() - interval '24 hours'
               AND NOT (source = 'schedule' AND event = 'close')
             GROUP BY ref_id, source
            HAVING count(*) > %s
             ORDER BY count(*) DESC
             LIMIT 50
            """,
            (SPIN_LOOP_EVENTS_24H,),
        ).fetchall()
    out: list[Symptom] = []
    for r in rows:
        ref_id, source, last_event, n = int(r[0]), str(r[1]), r[2], int(r[3])
        out.append(
            Symptom(
                category="spin-loop",
                ref_id=ref_id,
                title=f"{source} on #{ref_id}",
                detail=(
                    f"{n} {source} events in 24h (last: {last_event or '?'}) "
                    f"— a worker is re-claiming this ref every pass; check "
                    f"the {source} claim predicate's backoff/retry window"
                ),
            )
        )
    return out


# ── plan-tick spin (planner re-minting without converging) ──────────


def _detect_plan_tick_spins(store: Store) -> list[Symptom]:
    """Planner parents re-minting many ``plan_tick`` jobs in 24h.

    The resume-streak cap (``meta.plan_tick_resume_streak``) only bubbles an
    *exhaustion* loop (max-turns / timeout). A tick that runs to a clean
    ``STATUS:succeeded`` every pass (verdict: continue) but never resolves the
    task — because its deliverable keeps failing — re-mints forever with no
    streak and no ``child-failed`` bubble (observed: ``nanotrans_auto``
    authoring tex it couldn't address, ~47 ticks/48h). This count-based net
    catches that, mirroring the ``ref_events`` spin detector: a parent minting
    more than :data:`PLAN_TICK_REMINT_24H` plan_tick jobs in 24h is almost
    certainly stuck — usually a repo bug blocking the deliverable, or a task
    that needs splitting.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT j.parent_id, p.title, count(*)::int AS n
              FROM refs j
              JOIN refs p ON p.ref_id = j.parent_id
             WHERE j.kind = 'job'
               AND j.meta->>'job_type' = 'plan_tick'
               AND j.created_at > now() - interval '24 hours'
               AND j.parent_id IS NOT NULL
               AND p.retired_at IS NULL
             GROUP BY j.parent_id, p.title
            HAVING count(*) > %s
             ORDER BY count(*) DESC
             LIMIT 50
            """,
            (PLAN_TICK_REMINT_24H,),
        ).fetchall()
    return [
        Symptom(
            category="plan-tick-spin",
            ref_id=int(r[0]),
            title=_first_line(r[1]),
            detail=(
                f"planner minted {int(r[2])} plan_tick jobs in 24h without "
                f"converging (> {PLAN_TICK_REMINT_24H}); each tick 'succeeds' "
                "but the task never resolves — likely a repo bug blocking the "
                "deliverable, or the task needs splitting"
            ),
        )
        for r in rows
    ]


# ── quest-loop failing (coordinator re-mint spin on real failure) ──


def _detect_quest_loop_failures(store: Store) -> list[Symptom]:
    """Quests whose ``quest_tick`` loop keeps resting ``STATUS:failed`` (RC1).

    A quest's coordinator loop rests ``failed`` only after ``_max_tick_failures``
    consecutive hard failures (``workers/job_types/quest_tick.py``) — a
    persistent break, not a transient blip (``paused`` states don't count). The
    reconciler's RC1 backoff (``quest/loop.py``) now spaces the re-mint
    out to a 30 min → 6 h cadence instead of every worker pass, but it cannot
    *fix* the break — so a genuinely-broken quest keeps failing at the ceiling
    cadence. This counts distinct ``quest_tick`` loops per quest that became
    ``STATUS:failed`` in the last 24h; more than :data:`QUEST_LOOP_FAIL_24H`
    surfaces the quest so a human resolves or abandons it. Mirrors
    ``_detect_plan_tick_spins`` (the same "coordinator succeeds/fails every tick
    but the work never resolves" shape, on the quest lane).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT j.parent_id, q.title, count(*)::int AS n,
                   max(rt.created_at) AS last_failed
              FROM refs j
              JOIN refs q ON q.ref_id = j.parent_id
              JOIN ref_tags rt ON rt.ref_id = j.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE j.kind = 'job'
               AND j.retired_at IS NULL
               AND j.meta->>'job_type' = 'quest_tick'
               AND j.parent_id IS NOT NULL
               AND q.retired_at IS NULL
               AND t.namespace = 'STATUS'
               AND t.value = 'failed'
               AND rt.created_at > now() - interval '24 hours'
             GROUP BY j.parent_id, q.title
            HAVING count(*) > %s
             ORDER BY count(*) DESC
             LIMIT 50
            """,
            (QUEST_LOOP_FAIL_24H,),
        ).fetchall()
    return [
        Symptom(
            category="quest-loop-failing",
            ref_id=int(r[0]),
            title=_first_line(r[1]),
            detail=(
                f"quest #{int(r[0])}'s quest_tick loop rested STATUS:failed "
                f"{int(r[2])}× in 24h (> {QUEST_LOOP_FAIL_24H}, last "
                f"{_hours_since(r[3]):.0f}h ago) — a persistent break the RC1 "
                "backoff is throttling but can't fix: check the "
                "loop's job_summary / job_event chunks for the failing tick "
                "(bad tier/endpoint config, a code error, or the GPU node down), then "
                "fix the cause or pause the quest"
            ),
        )
        for r in rows
    ]


# ── orphaned coordinator (dark: zero re-mint attempts) ─────────────


def _detect_orphaned_coordinator(store: Store) -> list[Symptom]:
    """Active coordinators whose newest loop failed and nothing re-minted.

    ``_detect_quest_loop_failures`` / ``_detect_plan_tick_spins`` both need
    *repeated* re-mints (a count over a threshold) to fire — they catch a
    spin, not a silence. A reconciler that stopped running entirely (the
    2026-07-26→30 agent-host worker-agent outage) produces exactly one failed
    row and then nothing, forever — invisible to either counter. This
    detector instead asks, per **active** coordinator lineage: is the
    *newest* loop terminal ``STATUS:failed``, and has it been that way
    longer than :data:`ORPHANED_COORDINATOR_STALE_HOURS`? Since "newest"
    is definitionally the most recent job in the lineage, a failed newest
    row already means no live/queued replacement exists — a fresh mint
    would itself be the newest row instead.

    Two coordinator lineages, unioned:

    * **quest lane** — an active quest (``STATUS:active``) grouped by its
      ``quest_tick`` / ``executor='coordinator'`` loop history.
    * **planner lane** — an open/doing todo with ``meta.llm_tier`` set (the
      planner-coroutine signature ``_candidate_parent_ids`` also keys on)
      grouped by its ``plan_tick`` child-job history. Parents already
      carrying a hard-block tag (``halt`` / ``halt:*`` / ``child-failed:*``)
      are excluded — those are already surfaced (``child-failed-parked``,
      ``halt:*`` on ``view='attention'``); this detector is for the case
      where *nothing* flagged it at all, e.g. an infra-class failure inside
      the bounded-retry window (:mod:`precis.utils.job_bubble`) whose
      retry never got a chance to run because dispatch itself is dark.

    Degrade-safe: the two-lineage query is more involved than the sibling
    single-table scans, so a read failure here (bad state, a schema drift)
    is caught and logged rather than raised — ``run_pass`` (``workers/
    runner.py``) wraps a whole ref-pass in try/except, so an uncaught
    exception here would silently skip *every other* detector this cycle
    too; catching locally keeps this detector's blast radius to itself.
    """
    try:
        return _detect_orphaned_coordinator_unsafe(store)
    except Exception:
        log.warning("nursery: _detect_orphaned_coordinator raised", exc_info=True)
        return []


def _detect_orphaned_coordinator_unsafe(store: Store) -> list[Symptom]:
    with store.pool.connection() as conn:
        quest_rows = conn.execute(
            """
            WITH newest AS (
                SELECT DISTINCT ON (j.parent_id)
                       j.parent_id AS coord_id, j.ref_id AS job_id,
                       t.value AS status, rt.created_at AS status_at
                  FROM refs j
                  JOIN ref_tags rt ON rt.ref_id = j.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
                 WHERE j.kind = 'job' AND j.retired_at IS NULL
                   AND j.meta->>'job_type' = 'quest_tick'
                   AND j.meta->>'executor' = 'coordinator'
                   AND j.parent_id IS NOT NULL
                 ORDER BY j.parent_id, j.ref_id DESC
            )
            SELECT n.coord_id, q.title, n.job_id, n.status_at
              FROM newest n
              JOIN refs q ON q.ref_id = n.coord_id
             WHERE q.kind = 'quest' AND q.retired_at IS NULL
               AND EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = q.ref_id
                      AND t.namespace = 'STATUS' AND t.value = 'active'
               )
               AND n.status = 'failed'
               AND n.status_at < now() - %(stale)s::interval
             ORDER BY n.coord_id
             LIMIT 50
            """,
            {"stale": f"{ORPHANED_COORDINATOR_STALE_HOURS} hours"},
        ).fetchall()
        planner_rows = conn.execute(
            """
            WITH newest AS (
                SELECT DISTINCT ON (j.parent_id)
                       j.parent_id AS coord_id, j.ref_id AS job_id,
                       t.value AS status, rt.created_at AS status_at
                  FROM refs j
                  JOIN ref_tags rt ON rt.ref_id = j.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id AND t.namespace = 'STATUS'
                 WHERE j.kind = 'job' AND j.retired_at IS NULL
                   AND j.meta->>'job_type' = 'plan_tick'
                   AND j.parent_id IS NOT NULL
                 ORDER BY j.parent_id, j.ref_id DESC
            )
            SELECT n.coord_id, p.title, n.job_id, n.status_at
              FROM newest n
              JOIN refs p ON p.ref_id = n.coord_id
             WHERE p.kind = 'todo' AND p.retired_at IS NULL
               AND COALESCE(
                     (SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                       WHERE rt.ref_id = p.ref_id AND t.namespace = 'STATUS' LIMIT 1),
                     'open'
                   ) IN ('open', 'doing')
               AND (p.meta ? 'llm_tier')
               AND NOT EXISTS (
                   SELECT 1 FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                    WHERE rt.ref_id = p.ref_id AND t.namespace = 'OPEN'
                      AND (
                           t.value = 'halt'
                        OR t.value LIKE 'halt:%%'
                        OR t.value LIKE 'child-failed:%%'
                      )
               )
               AND n.status = 'failed'
               AND n.status_at < now() - %(stale)s::interval
             ORDER BY n.coord_id
             LIMIT 50
            """,
            {"stale": f"{ORPHANED_COORDINATOR_STALE_HOURS} hours"},
        ).fetchall()

    out: list[Symptom] = []
    for r in quest_rows:
        coord_id, title, job_id, status_at = int(r[0]), r[1], int(r[2]), r[3]
        dark_h = _hours_since(status_at)
        out.append(
            Symptom(
                category="orphaned-coordinator",
                ref_id=coord_id,
                title=_first_line(title),
                detail=(
                    f"quest #{coord_id} is active but its quest_tick loop's "
                    f"newest job (#{job_id}) rested STATUS:failed "
                    f"{dark_h:.1f}h ago (> {ORPHANED_COORDINATOR_STALE_HOURS}h "
                    "RC1 backoff ceiling) with no newer loop minted — the "
                    "reconciler that should have re-armed it isn't running "
                    "(check the worker-agent daemon), not merely backing off"
                ),
            )
        )
    for r in planner_rows:
        coord_id, title, job_id, status_at = int(r[0]), r[1], int(r[2]), r[3]
        dark_h = _hours_since(status_at)
        out.append(
            Symptom(
                category="orphaned-coordinator",
                ref_id=coord_id,
                title=_first_line(title),
                detail=(
                    f"todo #{coord_id} is an active planner but its plan_tick "
                    f"lineage's newest job (#{job_id}) rested STATUS:failed "
                    f"{dark_h:.1f}h ago (> {ORPHANED_COORDINATOR_STALE_HOURS}h) "
                    "with no newer child minted and no child-failed/halt tag — "
                    "likely an infra retry (utils/job_bubble.py) that "
                    "never got a dispatch pass to act on it; check whether "
                    "dispatch is running"
                ),
            )
        )
    return out


# ── worker health (daemon liveness, not the todo graph) ───────────


def _restart_storm_detail(process: str, host: str, n: int, platform: str | None) -> str:
    """Hedged, OS-aware body for a worker-restart finding.

    The detector counts boot rows; it cannot see *why* a daemon restarted,
    so it must not assert a cause. A restart storm is one of two things and
    the count alone can't tell them apart: (a) repeated **deploy bounces** (a
    burst of `/go` ship+deploys, each of which restarts every worker
    unconditionally — the 2026-07-06 GPU-node case), or (b) a **crash / OOM
    cull** (the agent-host jetsam case). The old text hardcoded "not a deploy
    bounce … macOS jetsam" + a `launchctl` command, which was flatly wrong on
    a Linux host. ``platform`` (from the boot row payload; NULL on pre-fix
    boots) selects the right diagnostic command.
    """
    base = (
        f"{process} on {host} relaunched {n} times in the last hour "
        f"(> {WORKER_RESTART_STORM_1H}) — a restart storm. Each kill mid-job "
        "orphans in-flight work (swept + re-run at the stuck-job clock). The "
        "boot count can't tell the cause apart: either (a) repeated deploy "
        "bounces (a burst of ship+deploys restarting every worker), or (b) a "
        "crash / OOM cull. "
    )
    if platform == "darwin":
        how = (
            "Diagnose (macOS): `launchctl print system/<label>` for "
            "`immediate reason = inefficient` (jetsam) + wired-RAM pressure; "
            "correlate the boot timestamps with recent deploys."
        )
    elif platform and platform.startswith("linux"):
        how = (
            "Diagnose (Linux): `journalctl -u <unit> -n50` — a clean external "
            "`Stopping→Stopped→Started` cycle is a deploy bounce; a signal / "
            "non-zero exit (or an oom-killer line in `dmesg`) is a crash. "
            "Correlate the boot timestamps with recent deploys."
        )
    else:
        how = (
            "Diagnose: correlate the boot timestamps with recent deploys; on "
            "macOS check `launchctl print` for jetsam + wired-RAM pressure, on "
            "Linux `journalctl -u <unit>` for an external stop vs a signal/OOM "
            "exit."
        )
    return base + how


def _detect_worker_restart_storms(store: Store) -> list[Symptom]:
    """Daemons relaunching abnormally often in the last hour.

    Counts explicit ``worker: started`` boot rows (emitted at
    :func:`precis.cli.worker.run` startup) per ``(host, process)``. A
    count over :data:`WORKER_RESTART_STORM_1H` is a restart storm — either a
    jetsam/OOM cull loop or a deploy-bounce burst; the message hedges the
    cause and tailors the diagnostic command to the host's ``platform`` (read
    from the boot row payload). Forward-looking: only fires once the
    boot-row-emitting build is deployed and a worker actually thrashes.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT host, process, count(*)::int AS n,
                   max(payload->>'platform') AS platform
              FROM worker_logs
             WHERE message = 'worker: started'
               AND process IS NOT NULL
               AND ts > now() - interval '1 hour'
             GROUP BY host, process
            HAVING count(*) > %s
             ORDER BY count(*) DESC
             LIMIT 50
            """,
            (WORKER_RESTART_STORM_1H,),
        ).fetchall()
    return [
        Symptom(
            category="worker-restart",
            ref_id=None,
            fingerprint_key=f"worker-restart:{r[0]}:{r[1]}",
            title=f"{r[1]} on {r[0]} restarted {int(r[2])}× in 1h",
            detail=_restart_storm_detail(str(r[1]), str(r[0]), int(r[2]), r[3]),
        )
        for r in rows
    ]


def _platform_recovery_hint(platform: str | None) -> str:
    """OS-aware daemon-restart command, shared by dead-worker + host-dark.

    ``platform`` comes from ``host_heartbeat.meta->>'platform'``
    (``platform.system()`` — ``"Darwin"``/``"Linux"``, title-cased),
    normalized to lower-case before comparing so both naming conventions
    land the same branch. Factored out of :func:`_dead_worker_detail`
    (gr180078) so :func:`_host_dark_detail` (gr186752) doesn't duplicate
    the OS hedge.
    """
    norm = (platform or "").lower()
    if norm == "darwin":
        return "Recover (macOS): `launchctl kickstart -k system/<label>`."
    if norm.startswith("linux"):
        return "Recover (Linux): `systemctl restart <unit>`."
    return (
        "Recover: `launchctl kickstart -k system/<label>` on macOS, "
        "`systemctl restart <unit>` on Linux."
    )


def _dead_worker_detail(
    process: str, host: str, silent_h: float, platform: str | None
) -> str:
    """Hedged, OS-aware body for a dead-worker finding (gr180078).

    Mirrors :func:`_restart_storm_detail`'s platform hedge — the old text
    hardcoded ``launchctl kickstart -k``, which is meaningless on the
    Linux/systemd GPU node. ``platform`` here comes from
    ``host_heartbeat.meta->>'platform'`` (``platform.system()`` —
    ``"Darwin"``/``"Linux"``, title-cased, unlike the boot row's
    ``sys.platform``), normalized to lower-case before comparing so both
    naming conventions land the same branch.
    """
    base = (
        f"{process} on {host} has written no log for {silent_h:.1f}h "
        f"(> {DEAD_WORKER_SILENCE_MIN}min) while the host is otherwise alive "
        "— the daemon is dead or wedged. If it is the agent worker, "
        "plan_tick / claude_inproc jobs stall cluster-wide. "
    )
    return (
        base
        + _platform_recovery_hint(platform)
        + " Or: `scripts/restart-worker-and-watch` (OS-agnostic)."
    )


def _host_dark_detail(
    host: str,
    silent_h: float,
    platform: str | None,
    meta: dict[str, Any] | None = None,
) -> str:
    """Hedged, OS-aware body for a host-dark finding (gr186752).

    The complement of :func:`_dead_worker_detail`: since the heartbeat pass
    runs *inside* the same per-host worker it reports on, a dead
    single-writer host takes its own liveness signal down with it and drops
    out of ``dead-worker``'s ``host_alive`` gate (by design, so one dead
    host doesn't fan out into one alert per daemon it ran) — this is the one
    alert that case still needs. ``platform`` comes from the stale
    heartbeat row's own ``meta->>'platform'``, which persists even though
    the row itself has gone stale.

    gr681494: when the stale row's ``meta.worker_units.units`` snapshot is
    non-empty — units were up at the last beat — the detail also names the
    likely cause: a host whose OS is up but whose database credential broke
    looks exactly like this (its workers cannot authenticate, so nothing
    writes), which is a different fix than restarting daemons.
    """
    base = (
        f"{host}'s host_heartbeat has been silent {silent_h:.1f}h "
        f"(> {HOST_DARK_SILENCE_MIN}min) — the host itself looks dark, not "
        "just one daemon: the heartbeat pass runs inside the same worker "
        "process it reports on, so a dead single-writer host takes its own "
        "liveness signal down with it (gr186752). Every daemon on this host "
        "is presumed dead until the heartbeat resumes. "
    )
    units = ((meta or {}).get("worker_units") or {}).get("units") or {}
    if units:
        base += (
            f"If {host} is reachable, its workers may have lost database access. "
            "Units were running at the last heartbeat. Before restarting, check "
            "the worker log for `fe_sendauth: no password supplied` and verify "
            "the deployed database credentials. "
        )
    return (
        base
        + _platform_recovery_hint(platform)
        + " Or: `scripts/restart-worker-and-watch` (OS-agnostic)."
    )


def _detect_dead_workers(store: Store) -> list[Symptom]:
    """Continuous daemons that have gone silent while their host is up.

    A worker in :data:`WORKER_CONTINUOUS_PROCESSES` that has written no
    ``worker_logs`` row for :data:`DEAD_WORKER_SILENCE_MIN` minutes is
    dead or wedged (a live one logs every loop). Gated on the host still
    being alive — some other process on it logged recently, or its
    ``host_heartbeat`` is fresh — so a whole-host / DB outage doesn't
    fan out into one false "dead worker" per daemon (that is a different,
    single failure). The :data:`DEAD_WORKER_LOOKBACK_DAYS` floor scopes it
    to daemons seen within log retention so a decommissioned worker
    eventually stops alarming — but is wide enough (30d) that a real
    multi-day outage never ages out and self-resolves (gr176223).

    ``platform`` (gr180078) prefers the freshest ``host_heartbeat.meta`` for
    the host — heartbeat is its own self-throttled pass, independent of the
    dead daemon, so it's the most reliable live signal for "what OS is this
    host" even while the daemon in question is silent.

    ``host_alive`` (gr186752): since §A/§L, heartbeat is written by the
    heartbeat worker *pass* (``workers/heartbeat.py``, system profile, 60s
    in-proc throttle) running inside the very worker process it reports
    on — it is NOT an independent watchdog on a separate lease. So on a
    single-worker host, a dead worker takes ``host_heartbeat`` down with it
    too: the host drops out of this CTE and every ``dead-worker`` finding
    for it self-suppresses — by design, one host-level fact shouldn't fan
    out into N per-daemon alerts. :func:`_detect_host_dark` is the deliberate
    complement that still raises exactly one critical for that case (a stale
    ``host_heartbeat`` row itself, not gated on any *other* liveness signal).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            WITH last_seen AS (
                SELECT host, process, max(ts) AS last_ts
                  FROM worker_logs
                 WHERE process = ANY(%(procs)s)
                   AND ts > now() - (%(lookback_days)s || ' days')::interval
                 GROUP BY host, process
            ),
            host_alive AS (
                SELECT host FROM worker_logs
                 WHERE ts > now() - interval '3 minutes'
                 GROUP BY host
                UNION
                SELECT host FROM host_heartbeat
                 WHERE ts > now() - interval '3 minutes'
            ),
            host_platform AS (
                SELECT DISTINCT ON (host) host, meta->>'platform' AS platform
                  FROM host_heartbeat
                 ORDER BY host, ts DESC
            )
            SELECT ls.host, ls.process, ls.last_ts, hp.platform
              FROM last_seen ls
              LEFT JOIN host_platform hp ON hp.host = ls.host
             WHERE ls.last_ts < now() - (%(silence_min)s || ' minutes')::interval
               AND ls.host IN (SELECT host FROM host_alive)
             ORDER BY ls.last_ts ASC
             LIMIT 50
            """,
            {
                "procs": list(WORKER_CONTINUOUS_PROCESSES),
                "silence_min": DEAD_WORKER_SILENCE_MIN,
                "lookback_days": DEAD_WORKER_LOOKBACK_DAYS,
            },
        ).fetchall()
    out: list[Symptom] = []
    for host, process, last_ts, platform in rows:
        silent = _hours_since(last_ts)
        out.append(
            Symptom(
                category="dead-worker",
                ref_id=None,
                fingerprint_key=f"dead-worker:{host}:{process}",
                title=f"{process} on {host} silent {silent:.1f}h",
                detail=_dead_worker_detail(str(process), str(host), silent, platform),
            )
        )
    return out


#: How fresh a ``nas_ok_by_process`` entry's ``ts`` must be to alert. Wider
#: than the legacy 5-min heartbeat gate: web/serve attest every ~10 min.
NAS_ATTEST_FRESH_MIN = 30


def _nas_attest_fresh(ts: Any) -> bool:
    """True when an attestation ``ts`` (ISO-8601, ``Z`` or offset) parses and
    is within :data:`NAS_ATTEST_FRESH_MIN`. Malformed -> False (never raises)."""
    if not isinstance(ts, str):
        return False
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (datetime.now(UTC) - dt).total_seconds() <= NAS_ATTEST_FRESH_MIN * 60


def _nas_denied_remedy(entry: dict[str, Any]) -> str:
    """The fix for one attested denial, by who macOS holds responsible
    (``launched_by``, see :func:`precis.workers.heartbeat.tcc_launch_class`)
    — TCC charges access to the responsible process, so the grant that
    fixes a launchd daemon is the wrong one for an SSH-started session."""
    exe = entry.get("exe") or "its python interpreter"
    target = entry.get("grant_target") or exe
    launched_by = entry.get("launched_by")
    if launched_by == "ssh":
        return (
            "macOS charges this process's file access to its SSH session, not "
            "a binary: enable System Settings > General > Sharing > Remote "
            "Login > 'Allow full disk access for remote users', then restart "
            "the session that runs it."
        )
    if launched_by == "terminal":
        return (
            f"macOS charges this process's file access to {target}, the app "
            "that launched its session: grant that app Full Disk Access "
            "(System Settings > Privacy & Security), then restart the session."
        )
    if launched_by == "other":
        return (
            f"macOS charges this process's file access to {target}: grant it "
            "Full Disk Access (System Settings > Privacy & Security), then "
            "restart the process."
        )
    return (
        f"Full Disk Access is granted per binary and this process's "
        f"interpreter lost it. Re-grant FDA to {target} in System Settings > "
        f"Privacy & Security > Full Disk Access, then `launchctl kickstart -k` "
        f"the daemon (kickstart keeps the old env, irrelevant here since FDA "
        f"is not env)."
    )


def _detect_nas_denied(store: Store) -> list[Symptom]:
    """Processes (or, for not-yet-redeployed hosts, whole hosts) locked out
    of /opt/nas.

    macOS grants Full Disk Access per binary, so each long-running process
    attests itself into ``host_heartbeat.meta.nas_ok_by_process`` (gr248866,
    see :mod:`precis.workers.heartbeat`); one symptom per (host, process)
    with a fresh (<``NAS_ATTEST_FRESH_MIN``) ``ok = false`` entry, naming the
    ``exe`` to re-grant. ``ok = null`` (transient probe error) never alerts.

    Legacy: a fresh (<5 min) row whose heartbeat interpreter reports
    top-level ``nas_ok = false`` still alerts — but only when the row carries
    no ``nas_ok_by_process`` entries, so a redeployed host doesn't
    double-alert. Root cause is almost always a Full Disk Access grant broken
    by a brew python upgrade; see OPEN-ITEMS 'gateway daemon NAS lockout'.
    """
    with store.pool.connection() as conn:
        att_rows = conn.execute(
            """
            SELECT host, meta->'nas_ok_by_process'
              FROM host_heartbeat
             WHERE jsonb_typeof(meta->'nas_ok_by_process') = 'object'
             ORDER BY host
            """
        ).fetchall()
        legacy_rows = conn.execute(
            """
            SELECT host, meta->>'nas_path' AS path, meta->>'nas_errno' AS errno
              FROM host_heartbeat
             WHERE ts > now() - interval '5 minutes'
               AND meta->>'nas_ok' = 'false'
               AND (jsonb_typeof(meta->'nas_ok_by_process') IS DISTINCT FROM 'object'
                    OR meta->'nas_ok_by_process' = '{}'::jsonb)
             ORDER BY host
             LIMIT 50
            """
        ).fetchall()
    out: list[Symptom] = []
    for host, by_process in att_rows:
        for process, entry in sorted((by_process or {}).items()):
            if not isinstance(entry, dict) or entry.get("ok") is not False:
                continue
            if not _nas_attest_fresh(entry.get("ts")):
                continue
            path = entry.get("path") or "/opt/nas/botshome"
            out.append(
                Symptom(
                    category="nas-denied",
                    ref_id=None,
                    fingerprint_key=f"nas-denied:{host}:{process}",
                    title=f"{process} on {host} locked out of the NAS",
                    detail=(
                        f"{process} on {host}: denied reading {path} (errno "
                        f"{entry.get('errno')}). " + _nas_denied_remedy(entry)
                    ),
                )
            )
    for host, path, _errno in legacy_rows:
        out.append(
            Symptom(
                category="nas-denied",
                ref_id=None,
                fingerprint_key=f"nas-denied:{host}",
                title=f"{host} launchd context locked out of the NAS",
                detail=(
                    f"{host}: EPERM reading {path or '/opt/nas/botshome'} from the "
                    "heartbeat's launchd context — every launchd/cron daemon on "
                    f"{host} is denied NAS access (ingest/fetch stalled). Almost "
                    "always a Full Disk Access grant that broke when `brew upgrade` "
                    "changed the venv python's cdhash. Re-grant FDA to the resolved "
                    "python in System Settings > Full Disk Access, then "
                    "`launchctl kickstart -k` the precis daemons. "
                    "See OPEN-ITEMS 'gateway daemon NAS lockout'."
                ),
            )
        )
    return out


def _detect_host_dark(store: Store) -> list[Symptom]:
    """Hosts whose ``host_heartbeat`` itself has gone stale (gr186752).

    The complement of ``dead-worker``'s ``host_alive`` gate (see that
    function's docstring): a stale heartbeat row IS the host-dark signal —
    no additional "is anything else alive" gate, since heartbeat going
    silent while its own host is up would mean the heartbeat pass alone
    died, which ``dead-worker`` already can't see either (heartbeat isn't in
    ``WORKER_CONTINUOUS_PROCESSES``) and is the exact scenario this
    detector exists to surface.

    A decommissioned host — whose ``host_heartbeat`` UPSERT row lingers
    forever, there being no DELETE — is excluded by an explicit
    ``meta.retired`` stamp (``precis heartbeat --retire <host>``), NOT by
    ageing out. It used to age out: the query required a ``worker_logs`` row
    within a 30-day lookback, and ``sweeper._gc_worker_logs`` prunes that
    table at the same 30 days, so a host that broke and stayed broke crossed
    both thresholds together and became permanently undetectable — the alert
    expired because its evidence was deleted, which is indistinguishable from
    someone judging the host retired
    (``docs/backlog/host-dark-ages-out-with-worker-logs-retention.md``).
    Retirement is now a decision someone records rather than a side effect of
    log retention, and this detector no longer reads ``worker_logs`` at all.

    Excludes rows whose ``meta.ephemeral`` is set (gr306275): a worker
    booted inside a container with no ``--hostname``/``PRECIS_HOST_NAME``
    advertises the container's throwaway ID as its identity
    (``heartbeat._resolve_host_ephemeral``) — once the container is torn
    down, that "host" never comes back and never existed as a fleet
    member, so it must not page critical for up to
    the retire marker nobody will ever set for it. A named-host row is never
    marked ephemeral and is unaffected.

    Belt on top of that stamp (gr331348): the identity *shape* is also
    excluded directly — a 12-hex host is a Docker container ID no matter
    what wrote it, and an out-of-fleet precis install running pre-stamp
    code (the gr331348 writer was a stale local compose stack) would
    otherwise re-open this alert class for as long as it runs. The regex
    mirrors ``heartbeat._CONTAINER_ID_RE`` (not imported — the detector
    must not depend on the module it watches).
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT hh.host, hh.ts, hh.meta
              FROM host_heartbeat hh
             WHERE hh.ts < now() - (%(silence)s || ' minutes')::interval
               AND (hh.meta->>'ephemeral') IS DISTINCT FROM 'true'
               AND (hh.meta->>'retired') IS NULL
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
             -- Tie-break on host (td681892): ``dark_advertised_by_host``
             -- suppresses unplaced asks for exactly the hosts this window
             -- selects, so a ts tie at the cap must pick the same 50.
             ORDER BY hh.ts ASC, hh.host
             LIMIT 50
            """,
            {
                "silence": HOST_DARK_SILENCE_MIN,
            },
        ).fetchall()
    out: list[Symptom] = []
    for host, ts, meta in rows:
        silent = _hours_since(ts)
        platform = meta.get("platform") if isinstance(meta, dict) else None
        out.append(
            Symptom(
                category="host-dark",
                ref_id=None,
                fingerprint_key=f"host-dark:{host}",
                title=f"{host} host_heartbeat silent {silent:.1f}h",
                detail=_host_dark_detail(str(host), silent, platform, meta),
            )
        )
    return out


#: Freshness gate for census-driven detectors: a ``host_heartbeat`` row
#: older than this is stale, so its ``meta.unadmitted`` /
#: ``meta.footprint_drift`` snapshots read as "no longer observed" rather
#: than "still true" — the alert self-resolves and ``host-dark`` owns the
#: page. Well past the default 60s beat for jitter.
UNADMITTED_FRESH_MIN = 5
#: ``footprint-drift`` spread arm: a ``(job_type, size)`` key needs this
#: many measured runs before its p95/p50 means anything (S2's cold-start
#: bound), and p95/p50 past this ratio means the size features miss the
#: driver (gr647996 §Metrics feedback).
FOOTPRINT_SPREAD_MIN_N = 20
FOOTPRINT_SPREAD_RATIO = 4.0


def _unadmitted_label(e: dict[str, Any]) -> str:
    """One census entry as the operator finds it: a container by name
    and image, a process group by command and pgid."""
    comm = e.get("comm")
    if e.get("container"):
        name = e["container"]
        return f"container {name}" + (f" ({comm})" if comm and comm != name else "")
    if e.get("pgid"):
        return f"{comm} (pgid {e['pgid']})"
    return str(comm)


def _detect_unadmitted_load(store: Store) -> list[Symptom]:
    """Hosts burning real load with no admitted holder (gr647996 S7b).

    The live complement of the S7a static ratchets: the heartbeat census
    (:func:`precis.workers.heartbeat._admission_census`) matches every
    over-threshold process group / container to a live
    ``resource_slot_holds`` row (a *local* holder pid or a
    ``job:<id>:<pgid>`` hold's named child group — a remote client's
    hold on this host's slots names no pid here), a running job's
    ``compute_handle`` / ``meta.container`` / deterministic container
    ``--name``, an init-managed service (``ppid == 1`` alone doesn't
    declare one — reparented orphans face the match too), descent
    from a running job's launch group — an agent CLI runs each tool
    command in its own process group inside the admitted session, while
    a synchronous ``host:<pid>`` hold covers only the group holding its
    pid, never that worker's detached children — or a live
    ``scripts/test --bg`` receipt whose detached supervisor reparents
    to init by design, keyed by a live reservation (the run's group or a
    recorded pid — a bare receipt is a tracker, not an admission;
    gr822654). A declared
    resident — a ``census.resident.<host>:<owner>:<name>`` setting whose
    owner ('*' = any) and name match, or a ``PRECIS_CENSUS_EXEMPT``
    regex — suppresses the entry before it lands; a declaration under
    any of the physical host's heartbeat identities (a ``<host>-<user>``
    builder's included) covers the whole machine (gr829137). What matches
    nothing
    writes to ``host_heartbeat.meta.unadmitted`` with a
    consecutive-``beats`` counter. Fire per host on any entry persisting
    two beats (a transient compile is one beat; the gr601479-class
    unadmitted gate/container is two). Entries carry
    ``{key, comm, rss_mb, cpu, beats}``. For processes, ``rss_mb`` is the
    physical footprint from ``top`` on Darwin when available, and ``ps``
    RSS otherwise. The ``gate`` key prefix marks a
    gate that ran unadmitted under the S5 outage fallback (no such
    writers yet — the arm is forward-looking). The detail names each
    container (not just its image) and its ready resident key, and each
    group's pgid, so the operator can find, stop or declare it. A
    long-running container is cleared by declaring it a per-host resident
    (census.resident setting) or by launching it through admission
    (gr824464).
    """
    from precis.workers.heartbeat import census_resident_key

    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT host, meta->'unadmitted' AS unadmitted
              FROM host_heartbeat
             WHERE ts > now() - (%(fresh)s || ' minutes')::interval
               AND jsonb_typeof(meta->'unadmitted') = 'array'
               AND jsonb_array_length(meta->'unadmitted') > 0
               AND (meta->>'ephemeral') IS DISTINCT FROM 'true'
               AND (meta->>'retired') IS NULL
             ORDER BY host
             LIMIT 50
            """,
            {"fresh": UNADMITTED_FRESH_MIN},
        ).fetchall()
    out: list[Symptom] = []
    for host, entries in rows:
        if not isinstance(entries, list):
            continue
        persistent = [
            e for e in entries if isinstance(e, dict) and int(e.get("beats") or 0) >= 2
        ]
        if not persistent:
            continue
        top = sorted(
            persistent, key=lambda e: float(e.get("rss_mb") or 0), reverse=True
        )[:5]
        shown = "; ".join(
            f"{_unadmitted_label(e)} mem={e.get('rss_mb')}MB cpu={e.get('cpu')}%"
            for e in top
        )
        # gr824464: the image alone can't say which container to inspect,
        # stop or declare — hand the operator the exact resident key.
        keys = sorted(
            {
                census_resident_key(host, "*", str(e["container"]))
                for e in top
                if e.get("container")
            }
        )
        declare = f" Container resident key(s): {', '.join(keys)}." if keys else ""
        out.append(
            Symptom(
                category="unadmitted-load",
                ref_id=None,
                fingerprint_key=f"unadmitted-load:{host}",
                title=f"{host}: {len(persistent)} unadmitted load source(s)",
                detail=(
                    f"{host}'s census found {len(persistent)} process group(s) / "
                    f"container(s) over the load threshold with no admitted "
                    f"holder for 2+ consecutive beats — {shown}. Every launch "
                    "must go through precis.workers.admission (gr647996): find "
                    "what launched these and route it through admit()/spawn(), "
                    "or declare it a standing resident of this host "
                    "(<owner> is the launching user — '*' matches any "
                    "owner and is required for a container, where <name> "
                    "is the exact container name or image): "
                    'create {"path": "job/put", "mode": "setting", "key": "census.resident.<host>:<owner>:<name>", "value": true, "reason": "<why>"}'
                    "." + declare
                ),
            )
        )
    return out


def _detect_footprint_drift(store: Store) -> list[Symptom]:
    """Measured usage outrunning what was admitted (gr647996 S7b).

    Two arms:

    * **per-host drift** — the census's ``meta.footprint_drift`` rows:
      a holder's measured group memory past ``admitted mem_mb`` × the
      heartbeat's drift margin. Each process contributes physical
      footprint on Darwin when available, and ``ps`` RSS otherwise.
    * **per-job-type spread** — ``job_footprint_summary`` keys whose
      ``rss_p95 / rss_p50 > 4``: the features minted at submit miss the
      size driver for that ``job_type``, so no footprint request can be
      right for it — flag for the feature extractor.
    """
    out: list[Symptom] = []
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT host, meta->'footprint_drift' AS drift
              FROM host_heartbeat
             WHERE ts > now() - (%(fresh)s || ' minutes')::interval
               AND jsonb_typeof(meta->'footprint_drift') = 'array'
               AND jsonb_array_length(meta->'footprint_drift') > 0
               AND (meta->>'ephemeral') IS DISTINCT FROM 'true'
               AND (meta->>'retired') IS NULL
             ORDER BY host
             LIMIT 50
            """,
            {"fresh": UNADMITTED_FRESH_MIN},
        ).fetchall()
    for host, entries in rows:
        if not isinstance(entries, list) or not entries:
            continue
        shown = "; ".join(
            f"{e.get('comm')} admitted={e.get('admitted_mb')}MB "
            f"measured={e.get('measured_mb')}MB"
            for e in entries[:5]
            if isinstance(e, dict)
        )
        out.append(
            Symptom(
                category="footprint-drift",
                ref_id=None,
                fingerprint_key=f"footprint-drift:host:{host}",
                title=f"{host}: measured usage over admitted footprint",
                detail=(
                    f"{host}: {shown}. Admitted memory undersized against "
                    "measured memory — feed to the footprint predictor "
                    "(gr647996 S2)."
                ),
            )
        )
    try:
        summaries = store.job_footprint_summary(days=30)
    except Exception:
        log.warning("nursery: footprint summary failed", exc_info=True)
        return out
    for s in summaries:
        p50, p95, n = s["rss_p50_mb"], s["rss_p95_mb"], int(s["n"])
        if n < FOOTPRINT_SPREAD_MIN_N or p50 <= 0:
            continue
        ratio = p95 / p50
        if ratio <= FOOTPRINT_SPREAD_RATIO:
            continue
        jt = str(s["job_type"])
        size = f" ({s['size_name']}={s['size_value']})" if s.get("size_name") else ""
        out.append(
            Symptom(
                category="footprint-drift",
                ref_id=None,
                fingerprint_key=f"footprint-drift:spread:{jt}",
                title=f"{jt}: footprint spread p95/p50 = {ratio:.1f}",
                detail=(
                    f"job_type {jt}{size}: rss p95 {p95}MB vs p50 {p50}MB "
                    f"(n={n}, ratio {ratio:.1f} > {FOOTPRINT_SPREAD_RATIO}) — "
                    "the minted size features miss this type's memory driver; "
                    "no footprint request can fit it. Extend the feature "
                    "extractor (gr647996 S2) or declare a size key."
                ),
            )
        )
    return out


#: Look-back for :func:`_detect_unattributed_claimants`; kept under the
#: ``worker_logs`` retention default (30d) so the alert outlives the pass
#: that first saw the claim by weeks, not hours.
UNATTRIBUTED_CLAIM_WINDOW_DAYS = 25


def _detect_unattributed_claimants(store: Store) -> list[Symptom]:
    """A non-fleet identity claimed work (gr458458) — one alert per identity.

    Separate from :func:`_detect_host_dark`, which deliberately ignores
    ephemeral ids for *darkness*. Here an identity is non-fleet when it
    wrote a ``claimed=N`` (N>0) pass line and is either a 12-hex container
    id or has no non-ephemeral ``host_heartbeat`` row. The first such line
    in the window names the first pass/process it touched and when;
    ``worker_logs`` carries no job ref, so that line is the closest
    attribution that exists. Fingerprint is per identity, so repeat claims
    only bump ``seen_count``.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (wl.host)
                   wl.host, wl.ts, wl.process, wl.pass, wl.message
              FROM worker_logs wl
             WHERE wl.ts > now() - (%(days)s || ' days')::interval
               AND wl.message ~ 'claimed=[1-9]'
               AND (
                    wl.host ~ '^[0-9a-f]{12}$'
                    OR NOT EXISTS (
                        SELECT 1 FROM host_heartbeat hh
                         WHERE hh.host = wl.host
                           AND (hh.meta->>'ephemeral') IS DISTINCT FROM 'true'
                    )
               )
             ORDER BY wl.host, wl.ts ASC
             LIMIT 50
            """,
            {"days": UNATTRIBUTED_CLAIM_WINDOW_DAYS},
        ).fetchall()
    out: list[Symptom] = []
    for host, ts, process, pass_, message in rows:
        out.append(
            Symptom(
                category="unattributed-claimant",
                ref_id=None,
                fingerprint_key=f"unattributed-claimant:{host}",
                title=f"non-fleet identity {host} claimed work",
                detail=(
                    f"{host} is not a registered fleet host (container id or no "
                    f"host_heartbeat row) but claimed work. First seen "
                    f"{ts:%Y-%m-%dT%H:%MZ}: process={process} pass={pass_} "
                    f"line={str(message)[:120]!r}. Find who launched it; set "
                    "PRECIS_HOST_NAME on legitimate workers."
                ),
            )
        )
    return out


def _detect_dispatch_stalls(store: Store) -> list[Symptom]:
    """The single agent-profile executor stopped claiming — planner dark.

    ``dispatch`` mints ``plan_tick`` (and other ``claude_inproc``) jobs on
    every node, but only the agent host's ``--profile=agent`` worker can *execute*
    them (it needs the hermes ``~/.claude`` OAuth / MCP state). So the
    executor is a cluster-wide single point of failure: if it is culled,
    401s, or never starts, every minted job sits ``STATUS:queued`` forever
    with no ``child-failed`` bubble, and other nodes' dispatch skips those
    parents (they already have a live child) — silent freeze (gripe 55748).

    Fire iff **work is waiting, nothing is running, and the lane has been
    quiet**: at least one ``claude_inproc`` job queued past
    :data:`DISPATCH_STALL_MINUTES`, zero jobs holding a live lease, no
    quota/window-parked job still awaiting its wake, and no
    sign of executor life inside :data:`DISPATCH_STALL_DEBOUNCE_S`. The
    "nothing running" gate is what distinguishes a dead executor from a
    healthy-but-backlogged one — a live executor grinding a long tick
    shows a running job with an unexpired ``meta.lease_until``, so a deep
    queue behind it does **not** alarm. The debounce gate (gr536350) is
    what distinguishes a dead lane from a *reconnecting* one: the gate
    reconnects in ~7s, and between the last job finishing and the next
    claim the lane reads "old queue, zero running" for seconds — four
    self-resolving criticals in ~4h. "Life" is the newest executor-side
    status stamp (``STATUS:*`` ``ref_tags.created_at`` for any value but
    ``queued`` — a mint or re-queue isn't the executor moving — or
    ``running``, whose claim stamp is covered by the lease check instead)
    or the newest ``running`` row's ``lease_until``: a lease that lapsed
    seconds ago was being renewed moments ago.

    A ``STATUS:waiting_time`` row with ``meta.pause_parks > 0`` and a
    ``meta.wake_when`` instant still in the future is *parked*, not stalled:
    the executor claimed it and deliberately slept it past a quota/cost
    window, and the wake_runner re-queues it at the instant (gr638954 — a
    queue of quota-parked ticks plus a handful of queued stragglers read as
    "zero running, no life" and paged a live, self-resuming lane). Any
    pending park means the lane paused itself inside a bounded window; the
    ``budget`` alert already pages the quota condition, so this detector
    stays silent until every park's wake has passed — a parked row whose
    wake is overdue should long since have been re-queued, so it no longer
    vouches for the lane. A single non-ref-scoped
    critical alert (one page, not one per stuck job); it auto-resolves
    the moment the queue drains.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            WITH inproc AS (
                SELECT j.created_at, j.meta,
                       (SELECT t.value
                          FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1) AS status,
                       (SELECT rt.created_at
                          FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id
                         WHERE rt.ref_id = j.ref_id AND t.namespace = 'STATUS'
                         LIMIT 1) AS status_at
                  FROM refs j
                 WHERE j.kind = 'job'
                   AND j.retired_at IS NULL
                   AND j.meta->>'executor' = 'claude_inproc'
            )
            SELECT
                count(*) FILTER (
                    WHERE status = 'queued'
                      AND created_at < now() - (%(mins)s || ' minutes')::interval
                )::int AS n_stalled,
                min(created_at) FILTER (
                    WHERE status = 'queued'
                      AND created_at < now() - (%(mins)s || ' minutes')::interval
                ) AS oldest,
                count(*) FILTER (
                    WHERE status = 'running'
                      AND (meta->>'lease_until') IS NOT NULL
                      AND (meta->>'lease_until')::timestamptz > now()
                )::int AS n_running,
                count(*) FILTER (
                    WHERE status = 'waiting_time'
                      AND COALESCE((meta->>'pause_parks')::int, 0) > 0
                      AND (meta->'wake_when'->'payload'->>'ts')::double precision
                          > extract(epoch FROM now())
                )::int AS n_parked,
                COALESCE(
                    GREATEST(
                        max(status_at) FILTER (
                            WHERE status NOT IN ('queued', 'running')
                        ),
                        max((meta->>'lease_until')::timestamptz) FILTER (
                            WHERE status = 'running'
                              AND (meta->>'lease_until') IS NOT NULL
                        )
                    ) > now() - (%(debounce)s || ' seconds')::interval,
                    false
                ) AS recent_life
              FROM inproc
            """,
            {"mins": DISPATCH_STALL_MINUTES, "debounce": DISPATCH_STALL_DEBOUNCE_S},
        ).fetchone()

    if row is None:
        return []
    n_stalled, oldest, n_running = int(row[0]), row[1], int(row[2])
    recent_life = bool(row[3])
    n_parked = int(row[4])
    # Work is waiting (queued past threshold) AND nothing is executing.
    if n_stalled == 0 or n_running > 0:
        return []
    # …but the lane parked itself inside a live quota/cost window: claimed
    # rows sleeping until their wake instant, not a dead executor. The
    # budget alert owns that page (gr638954).
    if n_parked > 0:
        return []
    # …but the lane moved inside the debounce window: a reconnect gap,
    # not a dead executor — don't page.
    if recent_life:
        return []
    oldest_h = _hours_since(oldest)
    return [
        Symptom(
            category="dispatch-stall",
            ref_id=None,
            fingerprint_key="dispatch-stall",
            title=f"planner stalled — {n_stalled} job(s) queued, none running",
            detail=(
                f"{n_stalled} claude_inproc job(s) stuck STATUS:queued (oldest "
                f"{oldest_h:.1f}h, > {DISPATCH_STALL_MINUTES}min) with zero live "
                "claims and no lane activity for "
                f">{DISPATCH_STALL_DEBOUNCE_S}s "
                "— the agent-profile executor (the agent host) is not claiming: "
                "dead/culled worker, OAuth-401, or the agent profile never "
                "started on any node. Minting is cluster-wide but execution is "
                "agent-host-only, so the planner is frozen cluster-wide. Recover: "
                "check the agent host's agent worker (`launchctl kickstart -k "
                "system/com.precis.worker.agent`) + `claude` OAuth; longer term, "
                "run the agent profile on a second host or wire local-model "
                "tool-calling so execution isn't single-homed."
            ),
        )
    ]


def _detect_worker_services_down(store: Store) -> list[Symptom]:
    """Report a sustained local service outage even when its queue is idle."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT substr(key, length('worker_service_down:') + 1)
              FROM app_state
             WHERE starts_with(key, 'worker_service_down:')
               AND updated_at < now() - interval '10 minutes'
             ORDER BY updated_at
             LIMIT 50
            """
        ).fetchall()
    out: list[Symptom] = []
    for (host_service,) in rows:
        host, _, service = str(host_service).partition(":")
        out.append(
            Symptom(
                category="worker-service-down",
                ref_id=None,
                fingerprint_key=f"worker-service-down:{host}:{service}",
                title=(
                    f"Worker service {host}:{service} has been down "
                    "for at least 10 minutes"
                ),
                detail="Check the owning worker's admission and liveness probe logs.",
            )
        )
    return out


def _detect_embed_lane_stalled(store: Store) -> list[Symptom]:
    """``embed_batch`` jobs queued with nothing completing — the embed
    lane is down (``docs/backlog/embedder-wedge-hardening.md``).

    The 2026-08-08→10 database-host incident: ``serve-embeddings`` startup dials
    HuggingFace Hub for revision metadata even with weights cached; when
    HF is slow/rate-limited the load hangs forever, and the process stays
    alive throughout — a restart-based watchdog just kicks it into the
    same hang again. Process-exists and even ``/readyz`` checks can pass
    right through this class of wedge, so job *outcomes* are the only
    truthful probe. State is read from ``STATUS:*`` ``ref_tags`` (never
    ``meta->>'last_status'`` — that's a compat mirror, not the source of
    truth).

    Fire iff **work is waiting and nothing is completing**: at least one
    ``embed_batch`` job ``STATUS:queued`` while zero ``embed_batch`` jobs
    transitioned to ``STATUS:succeeded`` in the last
    :data:`EMBED_LANE_STALL_WINDOW_MIN` minutes. ``embed_batch`` jobs are
    bounded (minutes each), so a healthy lane drains a queued backlog well
    inside the window — this does not fire on a merely deep-but-draining
    queue. A single non-ref-scoped critical alert (one page, not one per
    stuck job); auto-resolves the moment a job succeeds.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            """
            SELECT
                count(*) FILTER (WHERE t.value = 'queued')::int AS n_queued,
                count(*) FILTER (
                    WHERE t.value = 'succeeded'
                      AND rt.created_at > now() - (%(mins)s || ' minutes')::interval
                )::int AS n_recent_succeeded
              FROM refs j
              JOIN ref_tags rt ON rt.ref_id = j.ref_id
              JOIN tags t ON t.tag_id = rt.tag_id
             WHERE j.kind = 'job'
               AND j.retired_at IS NULL
               AND j.meta->>'job_type' = 'embed_batch'
               AND t.namespace = 'STATUS'
            """,
            {"mins": EMBED_LANE_STALL_WINDOW_MIN},
        ).fetchone()

    if row is None:
        return []
    n_queued, n_recent_succeeded = int(row[0]), int(row[1])
    if n_queued == 0 or n_recent_succeeded > 0:
        return []
    return [
        Symptom(
            category="embed-lane-stalled",
            ref_id=None,
            fingerprint_key="embed-lane-stalled",
            title=f"embed lane stalled — {n_queued} embed_batch job(s) queued, 0 succeeded",
            detail=(
                f"{n_queued} embed_batch job(s) STATUS:queued with zero "
                f"STATUS:succeeded transitions in the last "
                f"{EMBED_LANE_STALL_WINDOW_MIN} minutes — the embed lane is "
                "down even though the embedder process (and possibly "
                "/readyz) can look fine, e.g. a load wedged dialing "
                "HuggingFace Hub. Check the owning worker's embedder logs for a "
                "hung model load; "
                "restart alone may not clear it if the network condition "
                "persists."
            ),
        )
    ]


def _detect_lane_skipping(store: Store) -> list[Symptom]:
    """A job_type whose runs are mostly ``STATUS:cancelled`` — down while
    looking clean (gr346813).

    ``cancelled`` is a handler's *deliberate* skip (``diagnose_gripe`` /
    ``fix_gripe`` refusing without a containerized agent path; an OSS-backend
    skip), so it never counts as an error anywhere: no worker-log ERROR, no
    ``child-failed`` bubble, and a doctor reading err/warn sees a healthy
    fleet. The agent host ran 188 cancelled / 8 succeeded diagnose_gripe jobs over
    9 days that way before a manual outcome histogram caught it. Outcome
    tags are the truthful probe, as with ``embed-lane-stalled``; the window
    is read from ``ref_tags.created_at`` (the transition time).

    Fire per job_type iff, over :data:`LANE_SKIP_WINDOW_H`, cancelled >=
    :data:`LANE_SKIP_MIN_CANCELLED` and cancelled >= :data:`LANE_SKIP_RATIO`
    × succeeded — a lane with a few skips beside a healthy success rate is
    quiet, and so is a rarely-run lane. One ``warn`` alert per job_type
    (fingerprint ``lane-skipping:<job_type>``); auto-resolves when the ratio
    recovers. The detail quotes the newest skip's ``job_event`` line so the
    alert names the leg (token / daemon / image / timeout) when the handler
    recorded one.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            WITH outcomes AS (
                SELECT j.ref_id, j.meta->>'job_type' AS job_type, t.value AS status,
                       rt.created_at AS at
                  FROM refs j
                  JOIN ref_tags rt ON rt.ref_id = j.ref_id
                  JOIN tags t ON t.tag_id = rt.tag_id
                 WHERE j.kind = 'job'
                   AND j.retired_at IS NULL
                   AND t.namespace = 'STATUS'
                   AND t.value IN ('cancelled', 'succeeded')
                   AND rt.created_at > now() - (%(hours)s || ' hours')::interval
            ),
            per_type AS (
                SELECT job_type,
                       count(*) FILTER (WHERE status = 'cancelled')::int AS n_cancelled,
                       count(*) FILTER (WHERE status = 'succeeded')::int AS n_succeeded,
                       (array_agg(ref_id ORDER BY at DESC)
                          FILTER (WHERE status = 'cancelled'))[1] AS newest_cancelled
                  FROM outcomes
                 WHERE job_type IS NOT NULL
                 GROUP BY job_type
            )
            SELECT p.job_type, p.n_cancelled, p.n_succeeded,
                   (SELECT c.text FROM chunks c
                     WHERE c.ref_id = p.newest_cancelled
                       AND c.retired_at IS NULL
                       AND c.chunk_kind = 'job_event'
                     ORDER BY c.created_at DESC LIMIT 1) AS last_event
              FROM per_type p
             WHERE p.n_cancelled >= %(min_cancelled)s
               AND p.n_cancelled >= %(ratio)s * p.n_succeeded
             ORDER BY p.n_cancelled DESC
             LIMIT 50
            """,
            {
                "hours": LANE_SKIP_WINDOW_H,
                "min_cancelled": LANE_SKIP_MIN_CANCELLED,
                "ratio": LANE_SKIP_RATIO,
            },
        ).fetchall()

    out: list[Symptom] = []
    for job_type, n_cancelled, n_succeeded, last_event in rows:
        # Not _first_line: its 80-char cut would drop the leg the handler
        # appended after the fixed skip text.
        why = (
            last_event.split("\n", 1)[0][:240]
            if last_event
            else "(no job_event on the newest skip)"
        )
        out.append(
            Symptom(
                category="lane-skipping",
                ref_id=None,
                fingerprint_key=f"lane-skipping:{job_type}",
                title=(
                    f"{job_type} lane is skipping — {n_cancelled} cancelled vs "
                    f"{n_succeeded} succeeded in {LANE_SKIP_WINDOW_H}h"
                ),
                detail=(
                    f"{n_cancelled} {job_type} job(s) ended STATUS:cancelled against "
                    f"{n_succeeded} STATUS:succeeded in the last {LANE_SKIP_WINDOW_H}h — "
                    "a handler's clean-skip path is the lane's normal outcome, so "
                    "nothing else (err/warn counts, child-failed) shows it. "
                    f"Newest skip says: {why}"
                ),
            )
        )
    return out


# ── kind roster shrinkage (gr451358) ────────────────────────────────


def _kind_roster_regressions(prior: set[str], current: set[str]) -> set[str]:
    """Kinds ``prior`` advertised that ``current`` doesn't — the shrinkage.

    Pure set difference — factored out so the regression rule itself
    (as opposed to :func:`_detect_kind_shrinkage`'s SQL boot-roster
    shaping) is unit-testable without a database. Growth (``current``
    gaining a kind) and an empty ``prior`` (no earlier boot on record —
    nothing to regress against) both return the empty set; only a kind
    present before and absent now counts.
    """
    return prior - current


def _live_kind_registry() -> frozenset[str]:
    """Kinds the running code currently knows how to register —
    :func:`_detect_kind_shrinkage`'s retired-vs-lost distinction
    (gr452084 defect 3).

    Two sources, unioned:

    - :func:`precis.utils.kind_facts.all_declared_specs` — every
      built-in ``precis.handlers`` module's class-level ``KindSpec``,
      kept only when :meth:`~precis.protocol.KindSpec.is_available`
      is true (its declared ``requires_env``/``requires_secret``/
      ``requires_setting`` all resolve in *this* process). A kind
      whose module still exists but is credential-gated off here
      (``patent`` without an EPO OPS key, ``math`` without
      ``WOLFRAM_APP_ID``) reads as "known but unavailable" and drops
      out, same as a genuinely retired kind. A kind with no handler
      module at all (``nm``, folded into ``se``'s ``atomic`` mode) is
      never in this set.
    - Plugin **entry-point names** under
      :data:`precis.dispatch.PLUGIN_GROUP` — deliberately the bare
      metadata, never ``ep.load()``. Loading is the exact call that
      raised in the 2026-09-26 incident (a missing wheel broke
      ``se``'s import); the entry point's declaration survives that
      failure because the package is still installed, only one of its
      transitive imports isn't. Checking the name only, without
      importing, is what keeps a fleet-wide plugin outage firing
      instead of self-suppressing — the case this detector exists for.

    A slug in neither set was retired from the codebase (or never
    existed); :func:`_detect_kind_shrinkage` treats it like a
    deliberate removal, not a regression.

    Not a complete "known but unavailable here" oracle. File-root
    kinds (``markdown``/``plaintext``/``tex``) gate on ``PRECIS_ROOT``
    through an outer ``if`` in :func:`precis.dispatch.boot`, not a
    declared ``KindSpec.requires_env`` — so they read as available
    here even on a process with no root configured, and a genuine
    root-driven loss for one of them still fires. A pure optional-
    package gate (``calc``/sympy, ``provenance``/habanero) isn't
    declared on the spec either and has the same gap. Both are a
    documented residual, not a silently swallowed one.
    """
    from precis import dispatch as _dispatch
    from precis.utils import kind_facts

    declared = {
        spec.kind for spec in kind_facts.all_declared_specs() if spec.is_available()
    }
    # Through the module attribute (not a rebound `from ... import
    # entry_points`) so tests can stub it the same way
    # ``tests/test_dispatch.py``'s ``_patch_entry_points`` does for
    # ``_load_plugins`` itself.
    plugins = {ep.name for ep in _dispatch._entry_points(group=_dispatch.PLUGIN_GROUP)}
    return frozenset(declared | plugins)


def _detect_kind_shrinkage(store: Store) -> list[Symptom]:
    """A ``(host, process)``'s registered-kind roster shrank since its
    previous boot — gr451358.

    ``kind_provider`` (``store/_kinds_ops.py``) is upserted at every boot
    with a fresh ``last_seen`` for every kind the process currently
    advertises. A kind a process used to advertise but stopped simply
    never gets its ``last_seen`` bumped again — no boot deletes the row,
    it just goes stale. So for one ``(host, process)``, the rows
    clustered around ``max(last_seen)`` (within
    :data:`KIND_ROSTER_BOOT_SLOP_MIN`) are the *current* boot's roster,
    and the rows clustered around the next-most-recent ``last_seen``
    below that — still within :data:`KIND_ROSTER_LOOKBACK_DAYS` — are
    the *immediately preceding* boot's, and only that boot's:
    :func:`_kind_roster_regressions` does the actual comparison; this
    function only shapes the two sets per host/process and turns a
    non-empty (and registry-confirmed, see below) result into a
    finding.

    Three gr452084 guards on top of the plain roster diff:

    - **Skip ``process='unknown'``.** ``latest`` ignores the untagged
      identity (``PRECIS_PROCESS`` unset — throwaway containers and
      local dev; gr452084 defect 4). The write side already stops
      minting these rows (:meth:`Store.upsert_kind_providers`), but any
      still in the table before retention drains them would otherwise
      fold several unrelated processes on one real host into a single
      ``(host, "unknown")`` pair and diff their stitched-together
      rosters as a spurious shrinkage.
    - **Recency anchor.** ``latest`` only considers a ``(host,
      process)`` whose current boot is within
      :data:`DEAD_WORKER_LOOKBACK_DAYS` of ``now()``. A process that
      stopped booting weeks ago isn't a kind-shrinkage finding — it's
      ``dead-worker``'s job — and comparing its last two boots forever
      re-reports the same ancient transition on every later pass.
    - **Registry cross-check.** A ``missing`` kind that isn't in
      :func:`_live_kind_registry` was retired from (or is currently
      credential- or environment-gated out of) the code, not lost — gr452084's
      ``nm`` false positives (absorbed into ``se``, gone from every
      entry point) are exactly this. This must not become "no host
      currently advertises it": the ``se`` incident this detector
      exists for (gr451358) *is* a fleet-wide, still-registered kind
      going dark, and has to keep firing.

    This is the 2026-09-26 incident: a missing wheel package made a
    plugin's ``ep.load()`` raise, ``se`` silently dropped out of every
    fleet MCP server's roster (58 → 57 kinds), and nothing paged — only
    a web 502 got anyone to look. The boot-summary WARN escalation
    (:func:`precis.dispatch.boot`) catches the *cause* going forward at
    the moment it happens; this detector is the one that actually pages
    on every later nursery pass too, since a WARN line is easy to miss
    in a scroll of startup logs and the boot process for a headless
    fleet member has no reader at all.

    A ``(host, process)`` seen for the first time has no rows older than
    the boot-slop window, so :meth:`prior` is empty and nothing fires —
    first sight is not a regression. Severity is ``critical``: a lost
    kind is a capability outage for every route through that host,
    mirroring ``dead-worker`` / ``host-dark``.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            """
            WITH latest AS (
                SELECT host, process, max(last_seen) AS boot_ts
                  FROM kind_provider
                 WHERE process <> 'unknown'
                 GROUP BY host, process
                HAVING max(last_seen) > now()
                        - (%(dead_worker_lookback)s || ' days')::interval
            ),
            current AS (
                SELECT kp.host, kp.process,
                       array_agg(kp.slug) AS kinds
                  FROM kind_provider kp
                  JOIN latest l ON l.host = kp.host AND l.process = kp.process
                 WHERE kp.last_seen >= l.boot_ts - (%(slop)s || ' minutes')::interval
                 GROUP BY kp.host, kp.process
            ),
            prior_boot AS (
                SELECT kp.host, kp.process, max(kp.last_seen) AS boot_ts
                  FROM kind_provider kp
                  JOIN latest l ON l.host = kp.host AND l.process = kp.process
                 WHERE kp.last_seen < l.boot_ts - (%(slop)s || ' minutes')::interval
                   AND kp.last_seen > l.boot_ts - (%(lookback)s || ' days')::interval
                 GROUP BY kp.host, kp.process
            ),
            prior AS (
                SELECT kp.host, kp.process,
                       array_agg(kp.slug) AS kinds
                  FROM kind_provider kp
                  JOIN prior_boot pb ON pb.host = kp.host AND pb.process = kp.process
                 WHERE kp.last_seen >= pb.boot_ts - (%(slop)s || ' minutes')::interval
                   AND kp.last_seen <= pb.boot_ts
                 GROUP BY kp.host, kp.process
            )
            SELECT p.host, p.process, p.kinds, c.kinds, l.boot_ts
              FROM prior p
              JOIN latest l ON l.host = p.host AND l.process = p.process
              JOIN current c ON c.host = p.host AND c.process = p.process
             ORDER BY p.host, p.process
             LIMIT 50
            """,
            {
                "slop": KIND_ROSTER_BOOT_SLOP_MIN,
                "lookback": KIND_ROSTER_LOOKBACK_DAYS,
                "dead_worker_lookback": DEAD_WORKER_LOOKBACK_DAYS,
            },
        ).fetchall()
    registry = _live_kind_registry()
    out: list[Symptom] = []
    for host, process, prior_kinds, current_kinds, boot_ts in rows:
        missing = _kind_roster_regressions(
            set(prior_kinds or []), set(current_kinds or [])
        )
        missing &= registry
        if not missing:
            continue
        names = ", ".join(sorted(missing))
        out.append(
            Symptom(
                category="kind-shrinkage",
                ref_id=None,
                fingerprint_key=f"kind-shrinkage:{host}:{process}",
                title=f"{process} on {host} lost kind(s): {names}",
                detail=(
                    f"{process} on {host} advertised [{names}] in an earlier boot "
                    f"but not its latest ({_hours_since(boot_ts):.1f}h ago). Either "
                    "a handler import broke (missing/broken package — check that "
                    "boot's `precis dispatch boot:` log line, which escalates to "
                    "WARN and names the failed import(s) when this is the cause), "
                    "or the kind was deliberately disabled/removed "
                    "(PRECIS_KINDS_DISABLED, a retired plugin). This alert "
                    "self-resolves once the roster is stable across a later boot."
                ),
            )
        )
    return out


# ── small helpers ─────────────────────────────────────────────────


def _first_line(title: str | None) -> str:
    """Trim to one line for digest readability."""
    if not title:
        return "(no title)"
    head = title.split("\n", 1)[0]
    if len(head) > 80:
        head = head[:80].rstrip() + "…"
    return head


def _hours_since(ts: datetime | None) -> float:
    if ts is None:
        return 0.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return (datetime.now(UTC) - ts).total_seconds() / 3600.0


def _days_since(ts: datetime | None) -> float:
    return _hours_since(ts) / 24.0


__all__ = [
    "DISPATCH_STALL_MINUTES",
    "HOST_DARK_SILENCE_MIN",
    "LONG_WAIT_DAYS",
    "QUEST_LOOP_FAIL_24H",
    "SPIN_LOOP_EVENTS_24H",
    "STALE_CLAIM_HOURS",
    "STUCK_DOABLE_HOURS",
    "Symptom",
    "run_nursery_pass",
]
