"""Condition registry — declarative health probes with a bounded heal arm
(self-healing-spine Layer 2, slice 3).

One condition = one :class:`Condition` row: a SQL probe that returns
per-instance findings (empty = green), a severity, and optionally a
whitelisted heal request per finding. The hourly lane
(``health_digest``) evaluates the registry: findings become
:class:`~precis.workers.health_digest.CheckResult` rows (group
``condition``) and ride the digest's existing alert-sync / router /
push machinery unchanged; heals run through
:func:`~precis.workers.bounded_heal.run_bounded_heal`.

First rows (the gr204385 family — a handler dead inside a live worker
was invisible for 4 days):

* ``pass-dead-on-host`` — a handler that logged steadily on a
  ``(host, process)`` over the last 7 days has gone silent past budget
  while that host still heartbeats. Exact because ``runner.py`` logs
  every registered pass EVERY cycle, idle or not — silence means the
  handler is dead/wedged, not merely quiet. Names nothing still
  registers (a renamed/removed pass's leftover history — gr501991's
  ``_orcid_enrich_pass`` ghost) are excluded via
  :func:`_liveness_handler_names`. Handlers switched
  off live via ``service_config`` (prio 0) are excluded, as are worker
  units freshly observed inactive AND disabled by the host heartbeat.
  Missing/stale unit observations and failed/enabled units still alert.
  A ``service=``-gated scheduler cadence (``gripe_dispatch``,
  ``gripe_triage``, ``asks_triage``) is also excluded on a host its gate
  skips before the claim (:func:`_dark_at_cadence_gate`, gr635245): the
  scheduler logs a liveness row only for a fire it claimed, so that host
  is silent by design. The gate skips a host whose ``service_config``
  prio resolves to 0 (no row, or a 0 one; exact host over ``'*'``),
  whatever other hosts do; ``gripe_dispatch`` alone
  (``claim_when_dark``) skips it only while some row lights the service
  elsewhere.
  A scheduler outcome within the silence budget counts across hosts
  for cadences without host affinity — and so does the cadence's
  ``scheduler_leases.last_fired_at``, the synchronous claim record the
  buffered outcome row never lands without (gr834849) — model-free
  cadences only: a spending one claims before the daily-ceiling skip.
* ``rescue-pass-cadence`` — the rescue-critical passes (sweeper,
  nursery, quest_loop_reconcile) have a fleet-wide cadence SLO. For
  sweeper/nursery (system-profile, fast rotation, where a gap IS
  starvation) a gap alone means the rescuers themselves are starved
  (the 2026-08-12 bib_parse starvation: quest_loop_reconcile stretched
  to ~30 min). ``quest_loop_reconcile`` runs in the agent-profile
  rotation instead, where cycles legitimately stretch hours behind a
  long ``claude_inproc`` run — gap alone false-positived on 34% of its
  normal run intervals (gr204708) — so it also needs a demand probe:
  a gap only fires when an active quest has actually waited the whole
  budget with no live loop.
* ``pass-wedged`` — ``host_heartbeat.meta.activity`` shows a pass
  running for hours (fresh heartbeat, stale ``since`` — the dedicated
  heartbeat thread keeps ``ts`` fresh through a wedge, so both signals
  are needed; the database host sat 9 h in ``_bib_parse_pass`` this way).
* ``llm-degraded`` — error-rate per (model, transport, placement) over
  the last hour (``llm_call_log`` has the columns; nothing read them as
  health).
* ``dead-generation-claims`` — claims whose holder generation is
  provably replaced are persisting past the claim reaper's window: the
  reclaim lane itself is broken (the watcher's watcher).
* ``limiter-cap-full`` — the auto-seeded ``host:<netloc>`` limiter rows
  are at ``rate_limit.MAX_SEEDED_HOST_ROWS`` with none idle enough to
  evict, so a newly seen host runs unpaced (gr507345).
* ``limiter-refusing`` — a provider's
  ``external_rate_limits`` row has refused calls past a daily floor AND
  past half of the day's demand (``refused_today``/``day_used``/
  ``last_refused_at``, migration 0233 — written by every counted
  refusal: a starved bucket, a spent daily cap, a full ``llm-api``
  slot hold, or a live Retry-After park). The majority arm keeps a
  deliberately tight cap's routine overflow drip quiet (gr517747).
  Demand the shared limiter could not admit; self-clears once refusals
  stop or at the day rollover.
* ``local-serving-pressure`` — llm-lane-scheduler slice S0: sustained
  KV-cache use over threshold, retractions ticking, or host swap-in
  rising on a serving box, read from the ``serving_*`` columns the
  heartbeat pass scrapes into ``host_heartbeat_log``.
* ``llm-tier-regression`` — gr595546: a ladder offering's weekly gold-set
  pass rate dropped against the last recorded run — errored tasks count
  against the rate (td663780), so a partial outage can't hide behind a
  shrinking denominator — or a previously-scored offering came back
  void (nothing scored: all-errors or all-skipped). Model/wire/provider
  drift, including a provider silently swapping the model behind an id.
  Reads ``app_settings['llm_tier_regression:last']`` written by the
  weekly ``llm_tier_regression`` scheduler cadence.
* ``settings-env-shadowed`` — info-only (db-resident-settings.md slice 4):
  a host still has a registered setting's env var set locally (self-
  reported via ``host_heartbeat.meta.settings_env_present``) after a DB
  row has taken over resolution — cleanup visibility for the ansible-diet
  pass, not a failure.
* ``deploy-fleet-coverage`` — gr507870: a heartbeating host that the
  overlay puts in no deploy group keeps running its old release with
  deploys silently skipping it (the GPU node ran r82 through r86). Deploy-group
  membership lives only in the gitignored overlay, which a fleet host
  cannot read, so ``scripts/deploy`` publishes it into
  ``app_settings.deploy.fleet`` on every successful deploy; this probe
  diffs that ledger against ``host_heartbeat`` — uncovered live hosts and
  hosts whose ``meta.code_sha`` is not the deployed sha are findings.
  A managed builder lane's beat host is ``<host>-<user>`` (gr695674)
  while the ledger names the base host, so a slot whose base is covered
  counts as covered — when the beat carries the builder unit's
  ``boot_ids`` evidence and exactly one covered host is its dash-prefix
  (gr708881); the name alone never covers.
* ``backup-stale`` — gr738880: ``app_state`` ``backup.last_run_at``, which
  the DB-node backup scripts stamp only after a completed dump reached the
  NAS, is older than ``PRECIS_COND_BACKUP_STALE_H`` (36 h) — the nightly
  run was skipped by its free-space guard or failed. The DB node runs no
  precis worker, so this is the one place that skip becomes visible.
  No record is no finding.
* ``backup-failed`` — gr814304: a DB-node backup leg's EXIT trap stamped
  ``app_state`` ``backup.<kind>.failed_at`` / ``.error`` on a non-zero
  exit (pg_dump on a full disk, the free-space guard's skip, a failed
  archive/sync) and that leg has not completed since — its next success
  deletes the keys. The same-morning signal ``backup-stale`` cannot give:
  with two legs stamping the shared ``last_run_at``, one leg can fail for
  weeks without the stamp ever going 36 h stale (3 lost nights in 13).
  The stamp needs Postgres writable — exactly what a full data volume can
  break — so the trap also drops a node_exporter textfile metric on the
  system volume: the Prometheus ``PgBackupLegFailed`` rule is the
  DB-independent backstop for the nights this probe cannot see.

Heal arm: ``pass-dead-on-host`` / ``pass-wedged`` findings on the
``precis-worker`` process request **restart-once** — ssh + a sudoers
grant scoped to exactly one command per platform (``launchctl
kickstart -k system/com.precis.worker`` / ``systemctl restart
precis-worker``; provisioned by ``deploy/redeploy-precis.yml``),
``cap=1`` then gripe. Dark until ``PRECIS_RESTART_ONCE_ENABLED=1``:
the ssh mesh (deploy→deploy) must be verified per host before arming.
The healing host may be the sick host (a wedged *pass* leaves the
rotation live enough to run this) — that's fine: the attempt is burned
before the action, so a self-kill can't loop.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any

from precis.store import Store
from precis.workers.bounded_heal import HealSpec, run_bounded_heal
from precis.workers.health_digest import CheckResult
from precis.workers.runner import RESCUE_SERVICES, _emit_handler

log = logging.getLogger(__name__)

_GROUP = "condition"

#: Fresh-heartbeat gate shared by the host-scoped probes: a probe about a
#: host only fires while that host is provably alive (a dead host is the
#: nursery host-dark detector's business, not a per-pass condition).
_HOST_FRESH_MIN = 10


def _env_f(name: str, default: float) -> float:
    raw = os.environ.get(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


# ── finding / row shapes ─────────────────────────────────────────────────


@dataclass(frozen=True)
class HealRequest:
    """A whitelisted heal a finding asks for. ``action`` names an entry in
    :data:`_HEAL_ACTIONS` — never a raw command."""

    action: str
    host: str
    process: str


@dataclass(frozen=True)
class ConditionFinding:
    """One fired instance of a condition. ``key`` is the per-instance
    fingerprint suffix (drives per-instance alert auto-open/auto-close)."""

    key: str
    detail: str
    heal: HealRequest | None = None


@dataclass(frozen=True)
class Condition:
    """One registry row. ``probe`` returns fired instances (empty = green)
    and must only raise for a genuinely broken probe — that surfaces as one
    ``unknown`` check (never a false alarm)."""

    name: str
    severity: str  # "info" | "warn" — CheckResult's vocabulary
    probe: Callable[[Store], list[ConditionFinding]]
    detail_green: str = ""
    # kept on the row for the doc/report; the fast cadence wires up when the
    # first fast row lands (all current rows are hourly).
    cadence: str = field(default="hourly")


# ── probes ───────────────────────────────────────────────────────────────

#: Slow-lane pass-dead (gr500868). A rotation pass on a busy host logs a
#: claim line every cycle, but on an agent-profile host (the agent host's
#: fetch_oa / bib_parse: ~15 lines/day) it logs rarely enough to sit under
#: the 150-rows/7d floor, and an outage longer than the 7d window empties
#: its history entirely -- it went 8 days unalerted. So a second tier looks
#: back ``_PASS_DEAD_SLOW_LOOKBACK_DAYS`` and accepts a lower row floor, with
#: a looser silence budget (``_PASS_DEAD_SLOW_BUDGET_S``, > 7x the observed
#: ~1.6h inter-line gap, so ordinary quiet stretches don't fire). The tier
#: stops firing once a pass has been silent ``_PASS_DEAD_SLOW_MAX_SILENT_DAYS``
#: so a handler removed or renamed in code doesn't alert for the whole
#: lookback; two weeks of alerting is ample to have been seen.
_PASS_DEAD_SLOW_LOOKBACK_DAYS = 30
_PASS_DEAD_SLOW_BUDGET_S = 12 * 3600.0
_PASS_DEAD_SLOW_MIN_ROWS = 40
_PASS_DEAD_SLOW_MAX_SILENT_DAYS = 14

_PASS_DEAD_SQL = """
WITH live AS (
    SELECT host FROM host_heartbeat
     WHERE ts > now() - make_interval(mins => %(fresh_min)s)
), hist AS (
    SELECT host, process, payload->>'handler' AS handler,
           max(ts) AS last_seen,
           max(ts) FILTER (WHERE logger = 'precis.workers.scheduler'
                           AND message LIKE 'scheduler: cadence %% outcome %%'
                           AND payload->>'handler' = ANY(%(fleet_handlers)s))
               AS last_cadence_fire,
           count(*) FILTER (WHERE ts > now() - interval '7 days') AS n7d,
           count(*) AS nlong
      FROM worker_logs
     WHERE ts > now() - make_interval(days => %(lookback_d)s)
       AND payload ? 'handler'
     GROUP BY 1, 2, 3
), on_host AS (
    -- the handler's newest row on the host under *any* process: a pass
    -- moved to another lane (host-lanes --skip) is live there, not dead
    SELECT host, handler, max(last_seen) AS last_seen FROM hist GROUP BY 1, 2
), fleet AS (
    SELECT handler, max(last_fire) AS last_fire FROM (
        SELECT handler, max(last_cadence_fire) AS last_fire
          FROM hist
         WHERE last_cadence_fire IS NOT NULL
         GROUP BY handler
        UNION ALL
        -- The lease clock is the synchronous record of a won claim,
        -- stamped by the claim itself. The buffered worker_logs
        -- outcome row is lossier: a demoted flush or an older emitter
        -- (pre-gr551641, no liveness payload) never lands it, leaving
        -- a relocated cadence fleet-blind (gr834849).
        -- Model-free cadences only: a spending cadence claims before the
        -- daily-ceiling skip, so its claim is not proof of work.
        SELECT u.emit_handler, sl.last_fired_at
          FROM scheduler_leases sl
          JOIN unnest(%(lease_handlers)s::text[], %(lease_cadences)s::text[])
               AS u(emit_handler, cadence)
            ON sl.name = u.cadence
         WHERE sl.last_fired_at IS NOT NULL
    ) fires
     GROUP BY handler
)
SELECT h.host, h.process, h.handler,
       EXTRACT(EPOCH FROM (now() - h.last_seen)) / 3600.0 AS silent_h,
       EXTRACT(EPOCH FROM (now() - oh.last_seen)) / 3600.0 AS host_silent_h
  FROM hist h JOIN live l ON l.host = h.host
  JOIN on_host oh ON oh.host = h.host AND oh.handler = h.handler
  LEFT JOIN fleet f ON f.handler = h.handler
 WHERE (greatest(h.last_seen, f.last_fire) < now() - make_interval(secs => %(budget_s)s)
        AND h.n7d >= %(min_rows)s)
    OR (greatest(h.last_seen, f.last_fire) < now() - make_interval(secs => %(slow_budget_s)s)
        AND h.last_seen > now() - make_interval(days => %(slow_max_silent_d)s)
        AND h.nlong >= %(slow_min_rows)s)
 ORDER BY 1, 2, 3
"""


def _disabled_services(store: Store) -> set[tuple[str, str]]:
    """``(host, service)`` pairs switched off live (prio 0). ``'*'`` host
    rows apply to every host — returned with the literal ``'*'`` and
    matched by the caller."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT host, service FROM service_config WHERE prio = 0"
        ).fetchall()
    return {(str(r[0]), str(r[1])) for r in rows}


def _cadence_service_gates() -> dict[str, tuple[str, bool]]:
    """``payload.handler`` → ``(service, claim_when_dark)`` for every
    ``service=``-gated scheduler cadence, keyed on the name
    ``run_scheduler_pass`` logs a fire under."""
    from precis.workers.scheduler import CADENCES

    return {
        _emit_handler(cad.name, cad.name): (cad.service, cad.claim_when_dark)
        for cad in CADENCES
        if cad.service is not None
    }


def _service_prios(store: Store, services: set[str]) -> dict[str, dict[str, int]]:
    """``service → {host: prio}`` for the named services' ``service_config``
    rows (``'*'`` kept as a literal host)."""
    if not services:
        return {}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT service, host, prio FROM service_config WHERE service = ANY(%s)",
            (sorted(services),),
        ).fetchall()
    out: dict[str, dict[str, int]] = defaultdict(dict)
    for service, host, prio in rows:
        out[str(service)][str(host)] = int(prio)
    return out


def _dark_at_cadence_gate(
    host: str, gate: tuple[str, bool], prios: dict[str, dict[str, int]]
) -> bool:
    """True when ``run_scheduler_pass`` skips the cadence on ``host`` before
    the claim, so no fire and no liveness row is expected there.

    Mirrors the scheduler's gate: the host's resolved prio (exact-host row
    over ``'*'``, no row = dark) is 0, and — for a ``claim_when_dark``
    cadence — some row lights the service elsewhere. With no lit row
    anywhere such a cadence is claimed by the dark host too, so its
    silence there stays a finding."""
    service, claim_when_dark = gate
    rows = prios.get(service, {})
    if rows.get(host, rows.get("*", 0)) > 0:
        return False
    return not claim_when_dark or any(p > 0 for p in rows.values())


def _handler_service(handler: str) -> str:
    """Map a ``worker_logs`` payload handler back to its service name
    (``ServiceSpec.log_handler`` is ``log_name or name``)."""
    from precis.workers.registry import SERVICES

    for spec in SERVICES:
        if spec.log_handler == handler:
            return spec.name
    return handler


def _liveness_handler_names(store: Store) -> set[str]:
    """The ``worker_logs`` ``payload.handler`` values a live pass can still
    emit: every :class:`ServiceSpec` ``name`` and ``log_handler``, plus the
    dynamic ``axis:*`` services configured in ``service_config``. Other
    configuration rows cannot register a pass: retired static services
    can leave rows behind, and per-topic rows control ``classify_topics``.

    Silence on a name outside this set is leftover history from a renamed
    or removed pass — not a dead handler. gr501991: ``_orcid_enrich_pass``
    was minted only by the stuck-pass warning's ``__name__`` keying while
    the pass logged ``orcid_enrich``; when the pass stopped hanging the
    ghost name went silent and pass-dead fired on a name nothing writes.

    Membership here is the coarse "still registers" gate; a name in this
    set can still be unemittable — :func:`_shadowed_service_names` filters
    those at the probe."""
    from precis.workers.registry import SERVICES

    names = {s.name for s in SERVICES} | {s.log_handler for s in SERVICES}
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT service FROM service_config WHERE service LIKE 'axis:%'"
        ).fetchall()
    names.update(str(r[0]) for r in rows)
    return names


def _shadowed_service_names() -> set[str]:
    """Registry ``name`` tokens a divergent ``log_name`` shadows
    (``fetch`` → ``fetch_oa``, ``chase`` → ``finding_chase``, …).

    The runner mints a pass's ``payload.handler`` rows under its *log*
    identity on every path — success (``BatchResult.handler``), the
    deadline-abandon and crash rows, and ``activity``'s stuck warning —
    so the bare service token can never be emitted; its silence is the
    ``log_name`` row's business. Before that fix the error paths minted
    the token: ``fetch`` ended up a name only failure rows ever wrote,
    and when the deadline crashes stopped the token went silent and
    pass-dead fired on a live pass (gr506756, the gr501991 ghost shape on
    the opposite axis).
    """
    from precis.workers.registry import SERVICES

    return {s.name for s in SERVICES if s.log_name}


def _parked_workers(store: Store) -> set[tuple[str, str]]:
    """Fresh systemd observations of deliberate parking, not crashes.

    A sibling process can keep the host heartbeat fresh, so the unit
    snapshot needs its own timestamp. Unknown state never suppresses an
    expectation learned from cycle logs. Disabled alone is insufficient:
    a manually started disabled unit may still be serving work.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT host, meta->'worker_units' FROM host_heartbeat "
            "WHERE ts > now() - make_interval(mins => %s) "
            "AND meta ? 'worker_units'",
            (_HOST_FRESH_MIN,),
        ).fetchall()
    now = datetime.now(UTC)
    parked: set[tuple[str, str]] = set()
    for host, snapshot in rows:
        if not isinstance(snapshot, dict):
            continue
        try:
            observed = datetime.fromisoformat(snapshot["observed_at"])
            age_s = (now - observed).total_seconds()
        except (KeyError, TypeError, ValueError):
            continue
        if not 0 <= age_s < _HOST_FRESH_MIN * 60:
            continue
        units = snapshot.get("units")
        if not isinstance(units, dict):
            continue
        for process, state in units.items():
            if (
                isinstance(state, dict)
                and state.get("active_state") == "inactive"
                and state.get("unit_file_state") == "disabled"
            ):
                parked.add((str(host), str(process)))
    return parked


def _fresh_unit_lists(store: Store) -> dict[str, dict[str, object]]:
    """Installed-unit maps from fresh, well-formed heartbeat snapshots.

    A host-lanes retirement removes the lane's unit file, so its process is
    absent here while the host's other workers keep the heartbeat fresh.
    Absence is evidence only from a fresh snapshot that lists at least one
    unit (the heartbeat worker's own); anything else is unknown and left out.
    """
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT host, meta->'worker_units' FROM host_heartbeat "
            "WHERE ts > now() - make_interval(mins => %s) "
            "AND meta ? 'worker_units'",
            (_HOST_FRESH_MIN,),
        ).fetchall()
    now = datetime.now(UTC)
    out: dict[str, dict[str, object]] = {}
    for host, snapshot in rows:
        if not isinstance(snapshot, dict):
            continue
        try:
            observed = datetime.fromisoformat(snapshot["observed_at"])
            age_s = (now - observed).total_seconds()
        except (KeyError, TypeError, ValueError):
            continue
        units = snapshot.get("units")
        if 0 <= age_s < _HOST_FRESH_MIN * 60 and (isinstance(units, dict) and units):
            out[str(host)] = units
    return out


def _probe_pass_dead(store: Store) -> list[ConditionFinding]:
    from precis.workers.scheduler import CADENCES

    fleet_handlers = sorted(
        {
            _emit_handler(cad.name, cad.name)
            for cad in CADENCES
            if cad.host_affinity is None
        }
    )
    # A spending cadence advances its lease before the daily-ceiling skip,
    # so a claim proves nothing about work running: only model-free
    # cadences let the lease clock stand in for a missing outcome row.
    lease_pairs = sorted(
        {
            (_emit_handler(cad.name, cad.name), cad.name)
            for cad in CADENCES
            if cad.host_affinity is None and not cad.spends
        }
    )
    budget_s = _env_f("PRECIS_COND_PASS_DEAD_BUDGET_S", 4 * 3600.0)
    # ≥ ~1 row/hour over 7d — excludes one-off/manual handlers so a
    # deliberately-rare pass can't false-alarm.
    min_rows = int(_env_f("PRECIS_COND_PASS_DEAD_MIN_ROWS", 150))
    with store.pool.connection() as conn:
        rows = conn.execute(
            _PASS_DEAD_SQL,
            {
                "fresh_min": _HOST_FRESH_MIN,
                "fleet_handlers": fleet_handlers,
                "lease_handlers": [h for h, _ in lease_pairs],
                "lease_cadences": [c for _, c in lease_pairs],
                "budget_s": budget_s,
                "min_rows": min_rows,
                "lookback_d": _PASS_DEAD_SLOW_LOOKBACK_DAYS,
                "slow_budget_s": _env_f(
                    "PRECIS_COND_PASS_DEAD_SLOW_BUDGET_S", _PASS_DEAD_SLOW_BUDGET_S
                ),
                "slow_min_rows": int(
                    _env_f(
                        "PRECIS_COND_PASS_DEAD_SLOW_MIN_ROWS", _PASS_DEAD_SLOW_MIN_ROWS
                    )
                ),
                "slow_max_silent_d": _PASS_DEAD_SLOW_MAX_SILENT_DAYS,
            },
        ).fetchall()
    disabled = _disabled_services(store)
    gates = _cadence_service_gates()
    prios = _service_prios(store, {service for service, _ in gates.values()})
    parked = _parked_workers(store)
    installed = _fresh_unit_lists(store)
    live_names = _liveness_handler_names(store)
    shadowed = _shadowed_service_names()
    out: list[ConditionFinding] = []
    for host, process, handler, silent_h, host_silent_h in rows:
        if str(handler) not in live_names:
            continue  # renamed/removed pass — stale history, not a death
        if float(host_silent_h) * 3600.0 < budget_s:
            # The handler logged inside the budget on this host under
            # another process: it moved lanes (host-lanes ``--skip``, the
            # 8c813c1b7 hub_refine/job_claude_inproc move), so the old
            # lane's silence is by design and a restart of that lane
            # would heal nothing (gr558710).
            continue
        if str(handler) in shadowed:
            # A service token shadowed by its own ``log_name`` is never a
            # ``payload.handler`` emitter — the log name's row carries
            # this pass's liveness (gr506756).
            continue
        if (str(host), str(process)) in parked:
            continue
        service = _handler_service(str(handler))
        if (str(host), service) in disabled or ("*", service) in disabled:
            continue  # switched off on purpose — not a death
        gate = gates.get(str(handler))
        if gate is not None and _dark_at_cadence_gate(str(host), gate, prios):
            # The cadence's own ``service_config`` gate skips this host
            # before the claim (no row, while another host is lit): no
            # fire, no liveness row, and a restart would heal nothing
            # (gr635245).
            continue
        if (
            str(process).startswith("precis-worker")
            and str(host) in installed
            and str(process) not in installed[str(host)]
        ):
            # The lane's unit is gone from a fresh unit listing: retired on
            # purpose (host-lanes). Report that; a restart has no unit to
            # restart (gr495419).
            out.append(
                ConditionFinding(
                    key=f"pass-dead:{host}/{process}/{handler}",
                    detail=(
                        f"lane retired: {process} is not installed on {host} "
                        f"(fresh unit listing), so handler '{handler}' has been "
                        f"silent {float(silent_h):.1f}h by design, not a dead "
                        "handler. Clears when its log history ages out "
                        f"(7d, or {_PASS_DEAD_SLOW_MAX_SILENT_DAYS}d of silence)"
                    ),
                )
            )
            continue
        out.append(
            ConditionFinding(
                key=f"pass-dead:{host}/{process}/{handler}",
                detail=(
                    f"handler '{handler}' on {host}/{process} silent "
                    f"{float(silent_h):.1f}h (logged steadily before; "
                    "host still heartbeats) — dead handler inside a live "
                    "worker (the gr204385 class)"
                ),
                heal=HealRequest("restart-worker", str(host), str(process)),
            )
        )
    return out


#: Rescue-critical handlers: the passes other recovery depends on. A
#: fleet-wide gap here means the rescuers themselves are starved — much
#: tighter budget than the per-host pass-dead row. The same set
#: ``run_loop`` ages to the front of a saturated rotation.
_RESCUE_HANDLERS = RESCUE_SERVICES

_LATEST_QUEST_LOOP_CTE = """
WITH active_quests AS (
    SELECT r.ref_id AS quest_id, rt.created_at AS active_since
      FROM refs r
      JOIN ref_tags rt ON rt.ref_id = r.ref_id
      JOIN tags t ON t.tag_id = rt.tag_id
     WHERE r.kind = 'quest' AND r.retired_at IS NULL
       AND t.namespace = 'STATUS' AND t.value = 'active'
), latest_loop AS (
    SELECT DISTINCT ON (aq.quest_id)
           aq.quest_id, aq.active_since,
           j.ref_id AS job_id, j.meta->>'rest_reason' AS rest_reason,
           jt.value AS job_status, jrt.created_at AS status_since,
           j.meta->'wake_when'->>'kind' AS wake_kind,
           j.meta->'wake_when'->'payload'->>'ts' AS wake_ts
      FROM active_quests aq
      LEFT JOIN refs j
        ON j.kind = 'job' AND j.retired_at IS NULL
       AND j.meta->>'idem_key' = 'quest_tick:' || aq.quest_id
       AND j.meta->>'executor' = 'coordinator'
      LEFT JOIN ref_tags jrt ON jrt.ref_id = j.ref_id
      LEFT JOIN tags jt ON jt.tag_id = jrt.tag_id AND jt.namespace = 'STATUS'
     -- A job's non-STATUS tags (e.g. reaped:reboot-orphan) also match jrt,
     -- landing extra rows with jt NULL; the NULLS LAST tie-break makes
     -- DISTINCT ON deterministically keep the row carrying the STATUS value.
     ORDER BY aq.quest_id, j.ref_id DESC, jt.value NULLS LAST
)
"""

_QUEST_RECONCILE_DEMAND_SQL = (
    _LATEST_QUEST_LOOP_CTE
    + """SELECT 1
  FROM latest_loop
 WHERE (
         job_id IS NULL
         AND active_since < now() - make_interval(secs => %(budget_s)s)
       )
    OR (
         job_status IN ('succeeded', 'cancelled')
         AND NOT (job_status = 'succeeded' AND rest_reason = 'dry')
         AND status_since < now() - make_interval(secs => %(budget_s)s)
       )
 LIMIT 1
"""
)


def _quest_reconcile_demand(store: Store, budget_s: float) -> bool:
    """True iff some active quest has gone ``budget_s`` without a live
    ``quest_tick`` coordinator loop — an existence probe, not a finding
    list (the cadence probe only needs a yes/no per fired handler).

    A quest counts as "waiting" when its most-recent coordinator loop is
    terminal-and-remintable (``succeeded``/``cancelled``, excluding a dry
    rest) or missing entirely, and that state has held for the full
    budget. Deliberately excluded: a live loop (non-terminal STATUS), a
    ``failed`` most-recent loop (the escalating backoff in
    ``precis.quest.loop._failed_rest_cooldown_active`` is on purpose), and
    a dry rest (``succeeded`` + ``meta.rest_reason == 'dry'`` —
    ``_dry_rest_cooldown_active``'s cooldown, also on purpose). Alerting
    on either recreates the gr204708 false positive: the reconciler is
    deliberately resting, not starved.
    """
    with store.pool.connection() as conn:
        row = conn.execute(
            _QUEST_RECONCILE_DEMAND_SQL, {"budget_s": budget_s}
        ).fetchone()
    return row is not None


#: gr204708 — a gap alone false-positives on ``quest_loop_reconcile`` (its
#: agent-profile rotation legitimately stretches across hour-long
#: ``claude_inproc`` runs). A per-handler DEMAND probe answers "did work
#: actually wait the whole budget window", not just "was the pass quiet";
#: handlers absent from this table (sweeper, nursery — system-profile, fast
#: rotation, where a gap IS starvation) stay pure-cadence.
_RESCUE_DEMAND: dict[str, Callable[[Store, float], bool]] = {
    "quest_loop_reconcile": _quest_reconcile_demand,
}

_RESCUE_GAP_SQL = """
SELECT payload->>'handler' AS handler,
       EXTRACT(EPOCH FROM (now() - max(ts))) / 60.0 AS gap_min
  FROM worker_logs
 WHERE ts > now() - interval '7 days'
   AND payload->>'handler' = ANY(%(handlers)s)
 GROUP BY 1
HAVING max(ts) < now() - make_interval(secs => %(budget_s)s)
"""


def _probe_rescue_cadence(store: Store) -> list[ConditionFinding]:
    budget_s = _env_f("PRECIS_COND_RESCUE_GAP_BUDGET_S", 45 * 60.0)
    with store.pool.connection() as conn:
        alive = conn.execute(
            "SELECT 1 FROM host_heartbeat "
            " WHERE ts > now() - make_interval(mins => %s) LIMIT 1",
            (_HOST_FRESH_MIN,),
        ).fetchone()
        if alive is None:
            return []  # whole fleet dark — the dead-man's-switch class, not ours
        rows = conn.execute(
            _RESCUE_GAP_SQL,
            {"handlers": list(_RESCUE_HANDLERS), "budget_s": budget_s},
        ).fetchall()
    out: list[ConditionFinding] = []
    for r in rows:
        handler = str(r[0])
        gap_min = float(r[1])
        demand = _RESCUE_DEMAND.get(handler)
        if demand is not None and not demand(store, budget_s):
            continue  # idle gap, not starvation — nothing was waiting
        detail = (
            f"rescue-critical pass '{handler}' has not completed anywhere in "
            f"{gap_min:.0f} min (fleet-wide; hosts are alive) — "
            "pass-loop starvation (the 2026-08-12 bib_parse class)"
        )
        if demand is not None:
            detail += (
                " and work is waiting (an active quest has sat without a "
                "live loop past budget)"
            )
        out.append(ConditionFinding(key=f"rescue-gap:{handler}", detail=detail))
    return out


_PASS_WEDGED_SQL = """
SELECT hb.host, act.key AS process,
       act.value->>'pass' AS pass,
       EXTRACT(EPOCH FROM (now() - (act.value->>'since')::timestamptz)) / 3600.0
  FROM host_heartbeat hb, jsonb_each(hb.meta->'activity') AS act
 WHERE hb.ts > now() - make_interval(mins => %(fresh_min)s)
   AND NOT (act.value ? 'idle')
   AND (act.value->>'since') IS NOT NULL
   AND (act.value->>'since')::timestamptz
       < now() - make_interval(secs => %(budget_s)s)
"""


_QUEST_TICK_STALLED_SQL = (
    _LATEST_QUEST_LOOP_CTE
    + """SELECT quest_id, job_id, job_status,
       EXTRACT(EPOCH FROM (now() - CASE
           WHEN job_status = 'queued' THEN status_since
           ELSE to_timestamp(wake_ts::bigint)
       END)) / 60.0 AS stalled_min
  FROM latest_loop
 WHERE (
         job_status = 'queued'
         AND status_since < now() - make_interval(secs => %(budget_s)s)
       )
    OR (
         job_status = 'waiting_time' AND wake_kind = 'at_time'
         AND wake_ts ~ '^[0-9]+$'
         AND to_timestamp(wake_ts::bigint)
             < now() - make_interval(secs => %(budget_s)s)
       )
 ORDER BY quest_id
"""
)


def _probe_quest_tick_stalled(store: Store) -> list[ConditionFinding]:
    """gr465967 — a quest's live ``quest_tick`` loop is due but nothing
    picked it up. Two shapes, each held past budget (default 3h): the loop
    sits ``STATUS:queued`` (the coordinator never claimed it), or sits
    ``waiting_time`` with its ``at_time`` wake long past (``wake_runner``
    never re-queued it). Neither is a deliberate rest — a dry rest is
    ``succeeded`` and a quota/breaker pause parks the wake in the FUTURE —
    so this never fires on a quest that is merely resting. The 2026-10-04
    fleet-wide 6.5 h tick silence left no per-slice trail to root-cause;
    this names the quest and loop job while it is happening."""
    budget_s = _env_f("PRECIS_COND_QUEST_TICK_STALL_S", 3 * 3600.0)
    with store.pool.connection() as conn:
        alive = conn.execute(
            "SELECT 1 FROM host_heartbeat "
            " WHERE ts > now() - make_interval(mins => %s) LIMIT 1",
            (_HOST_FRESH_MIN,),
        ).fetchone()
        if alive is None:
            return []  # fleet dark — the dead-man's-switch class, not ours
        rows = conn.execute(_QUEST_TICK_STALLED_SQL, {"budget_s": budget_s}).fetchall()
    return [
        ConditionFinding(
            key=f"quest-tick-stalled:{qid}",
            detail=(
                f"quest qu{qid}: loop job {jid} is {status} and due "
                f"{float(stalled_min):.0f} min ago with no slice run "
                "(coordinator not claiming / wake_runner not waking it) — "
                "ticks silent for this quest"
            ),
        )
        for qid, jid, status, stalled_min in rows
    ]


def _probe_pass_wedged(store: Store) -> list[ConditionFinding]:
    budget_s = _env_f("PRECIS_COND_PASS_WEDGED_BUDGET_S", 2 * 3600.0)
    with store.pool.connection() as conn:
        rows = conn.execute(
            _PASS_WEDGED_SQL, {"fresh_min": _HOST_FRESH_MIN, "budget_s": budget_s}
        ).fetchall()
    parked = _parked_workers(store)
    return [
        ConditionFinding(
            key=f"pass-wedged:{r[0]}/{r[1]}",
            detail=(
                f"{r[0]}/{r[1]} has been inside pass '{r[2]}' for "
                f"{float(r[3]):.1f}h (heartbeat fresh — the dedicated thread "
                "beats through a wedge; the rotation is stuck)"
            ),
            heal=HealRequest("restart-worker", str(r[0]), str(r[1])),
        )
        for r in rows
        if (str(r[0]), str(r[1])) not in parked
    ]


#: ``features->>'gated'`` excludes router gate-outs (a breaker trip / cloud
#: throttle / saturated slot that never ran, gr516941): they log
#: ``errored`` lite rows, but a pause is demand queued, not a degraded wire —
#: a multi-hour quota pause would otherwise fire this warn alert at 100%
#: ``err_rate`` on every poll.
_LLM_DEGRADED_SQL = """
SELECT model, transport, COALESCE(placement, 'cloud') AS placement,
       count(*) AS n, avg(errored::int) AS err_rate
  FROM llm_call_log
 WHERE ts > now() - interval '60 minutes'
   AND (features->>'gated') IS DISTINCT FROM 'true'
 GROUP BY 1, 2, 3
HAVING count(*) >= %(min_calls)s AND avg(errored::int) >= %(err_rate)s
"""


def _probe_llm_degraded(store: Store) -> list[ConditionFinding]:
    min_calls = int(_env_f("PRECIS_COND_LLM_MIN_CALLS", 20))
    err_rate = _env_f("PRECIS_COND_LLM_ERR_RATE", 0.5)
    with store.pool.connection() as conn:
        rows = conn.execute(
            _LLM_DEGRADED_SQL, {"min_calls": min_calls, "err_rate": err_rate}
        ).fetchall()
    return [
        ConditionFinding(
            key=f"llm-degraded:{r[0]}/{r[1]}/{r[2]}",
            detail=(
                f"model {r[0]} via {r[1]} ({r[2]}) erroring at "
                f"{float(r[4]) * 100:.0f}% over the last hour ({int(r[3])} calls)"
            ),
        )
        for r in rows
    ]


#: Agentic ticks that ran to completion without a single *successful* precis
#: tool call — the 2026-08-15 zombie-loop signature: claude-tier spend with
#: zero store writes (broken tick-env DB credential; the MCP registered but
#: every verb died ``fe_sendauth``). The runner marks such ticks with a
#: ``no-precis-tools`` job_event; a burst of them means the tick environment
#: is dead, not that the tasks are hard. Detected here so the outage costs
#: minutes, not a silent $13/day.
#:
#: The leading-wildcard LIKE can't use an index — it row-filters the
#: ``chunk_kind = 'job_event'`` index subset, which the sweeper GCs by age,
#: so the scan stays bounded. If it ever surfaces in pg_stat, switch the
#: predicate to the existing ``tsv`` GIN index.
_TOOLLESS_TICKS_SQL = """
SELECT count(*) AS n, count(DISTINCT r.parent_id) AS parents
  FROM chunks c
  JOIN refs r ON r.ref_id = c.ref_id
 WHERE c.chunk_kind = 'job_event'
   AND c.created_at > now() - make_interval(secs => %(window_s)s)
   AND c.text LIKE '%%no-precis-tools%%'
"""


def _probe_toolless_agent_spend(store: Store) -> list[ConditionFinding]:
    window_s = _env_f("PRECIS_COND_TOOLLESS_WINDOW_S", 2 * 3600.0)
    min_ticks = int(_env_f("PRECIS_COND_TOOLLESS_MIN_TICKS", 3))
    with store.pool.connection() as conn:
        row = conn.execute(_TOOLLESS_TICKS_SQL, {"window_s": window_s}).fetchone()
    n = int(row[0] or 0) if row else 0
    if n < min_ticks:
        return []
    parents = int(row[1] or 0) if row else 0
    return [
        ConditionFinding(
            key="agent-ticks-toolless",
            detail=(
                f"{n} agentic tick(s) across {parents} parent todo(s) made "
                f"zero successful precis tool calls in the last "
                f"{window_s / 3600:.0f}h — claude-tier spend with no store "
                "writes. Check the tick env's DB credential / MCP "
                "registration (the 2026-08-15 fe_sendauth outage signature)."
            ),
        )
    ]


#: Claims (slot holds / zombie agentlogs) whose holder generation is
#: provably replaced but that are OLDER than the reaper's age floor plus a
#: full sweeper cycle — the epoch arm should have reclaimed them, so their
#: persistence means the reclaim lane itself is broken (sweeper dead, or
#: the reaper erroring every pass). The claims-vs-liveness panel, as a row.
_DEAD_GEN_HOLDS_SQL = """
SELECT h.holder_host, h.holder_process, count(*),
       EXTRACT(EPOCH FROM (now() - min(h.acquired_at))) / 60.0
  FROM resource_slot_holds h
 WHERE h.holder_boot_id IS NOT NULL
   AND h.acquired_at < now() - make_interval(secs => %(age_s)s)
   AND NOT EXISTS (
         SELECT 1 FROM host_heartbeat hb
          WHERE hb.host = h.holder_host
            AND hb.meta -> 'boot_ids' ->> h.holder_process = h.holder_boot_id
       )
 GROUP BY 1, 2
"""


def _probe_dead_generation_claims(store: Store) -> list[ConditionFinding]:
    age_s = _env_f("PRECIS_COND_DEAD_GEN_AGE_S", 30 * 60.0)
    with store.pool.connection() as conn:
        rows = conn.execute(_DEAD_GEN_HOLDS_SQL, {"age_s": age_s}).fetchall()
    return [
        ConditionFinding(
            key=f"dead-gen-claims:{r[0]}/{r[1]}",
            detail=(
                f"{int(r[2])} slot hold(s) held by a replaced generation of "
                f"{r[0]}/{r[1]} for {float(r[3]):.0f} min — the claim reaper "
                "should have reclaimed these within one sweeper pass; the "
                "reclaim lane looks broken"
            ),
        )
        for r in rows
    ]


_SETTINGS_ENV_SHADOWED_SQL = """
SELECT host, meta->'settings_env_present' AS keys
  FROM host_heartbeat
 WHERE ts > now() - make_interval(mins => %(fresh_min)s)
   AND meta ? 'settings_env_present'
"""


def _probe_settings_env_shadowed(store: Store) -> list[ConditionFinding]:
    """Visibility row, not a fault (db-resident-settings.md slice 4): a host
    still advertises (via ``host_heartbeat.meta.settings_env_present``,
    :func:`precis.settings.advertised_env_presence`) that a registered
    setting's env var is set locally, while the key now resolves from a DB
    row on this same host — the ansible template still sets the var, but it
    no longer does anything, and is safe to drop. Deliberately excludes
    unregistered/never-DB keys (``resolve`` only reports ``"db"`` for a
    registry hit with a live row)."""
    from precis.settings import REGISTRY, resolve

    with store.pool.connection() as conn:
        rows = conn.execute(
            _SETTINGS_ENV_SHADOWED_SQL, {"fresh_min": _HOST_FRESH_MIN}
        ).fetchall()
    out: list[ConditionFinding] = []
    for host, keys in rows:
        for key in keys or []:
            if key not in REGISTRY:
                continue
            _value, layer = resolve(key, store=store)
            if layer != "db":
                continue
            out.append(
                ConditionFinding(
                    key=f"settings-env-shadowed:{host}/{key}",
                    detail=(
                        f"{host} still has the env var for setting {key!r} "
                        "set locally, but a DB row now wins fleet-wide — "
                        "safe to drop from the ansible template"
                    ),
                )
            )
    return out


_ANALYSIS_STALE_SQL = """
SELECT COALESCE((SELECT id_value FROM ref_identifiers
                  WHERE ref_id = src.ref_id AND id_kind = 'cite_key'
                  ORDER BY created_at, id_value LIMIT 1),
                src.ref_id::text) AS slug,
       src.title, l.dst_ref_id,
       l.meta->>'sha' AS pinned, l.meta->>'at' AS pinned_at, e.sha AS current
  FROM links l
  JOIN refs src ON src.ref_id = l.src_ref_id AND src.retired_at IS NULL
  JOIN refs dst ON dst.ref_id = l.dst_ref_id AND dst.retired_at IS NULL
  JOIN LATERAL (
      SELECT payload->>'sha' AS sha
        FROM ref_events
       WHERE ref_id = l.src_ref_id AND source = 'cad' AND event = 'saved'
       ORDER BY event_id DESC
       LIMIT 1
  ) e ON TRUE
 WHERE l.relation = 'analyzed-by'
   AND COALESCE(l.meta->>'sha', '') <> ''
   AND e.sha IS DISTINCT FROM l.meta->>'sha'
 ORDER BY slug, l.dst_ref_id
"""


def _probe_analysis_stale(store: Store) -> list[ConditionFinding]:
    """Attached-models staleness (the closed attached-models-layer spec): an
    ``analyzed-by`` link pins the content sha of the design version the
    analysis ran against; ``cad_save`` records the current sha in a
    ``ref_events`` row. A mismatch means the design changed under the
    analysis — the number is stale and must be flagged loudly (a
    declared-but-drifted result is worse than none). Auto-closes when the
    analysis is re-attached (fresh pin) or either side is retired."""
    with store.pool.connection() as conn:
        rows = conn.execute(_ANALYSIS_STALE_SQL).fetchall()
    return [
        ConditionFinding(
            key=f"analysis-stale:{slug}/fi{dst_id}",
            detail=(
                f"analysis fi{dst_id} of cad {slug!r} ({title}) predates the "
                f"current design (pinned {pinned} at {pinned_at}, design now "
                f"{current}) — re-run the analysis and re-attach, or detach it"
            ),
        )
        for slug, title, dst_id, pinned, pinned_at, current in rows
    ]


def _probe_backup_stale(store: Store) -> list[ConditionFinding]:
    """The nightly DB backup has stopped stamping its completion (gr738880).

    The DB-node backup legs (``pg_backup.sh`` and ``pg_backup_dir.sh``)
    stamp ``app_state`` ``backup.last_run_at`` (ISO UTC), ``.last_size_bytes``
    and ``.last_kind`` only after a dump completed AND reached the NAS. A
    night skipped by the free-space guard, or failed, is otherwise just a
    line in a log nobody reads, and the DB node runs no precis worker to
    alert on it. No record (a dev instance, or a prod whose scripts predate
    the stamp) is not a finding: ``/facts`` already says "no in-DB record".
    An unparseable stamp is one, not a swallowed error. Auto-closes when the
    next completed run restamps."""
    raw = store.get_setting("backup.last_run_at")
    if raw is None:
        return []
    threshold_h = _env_f("PRECIS_COND_BACKUP_STALE_H", 36.0)
    kind = store.get_setting("backup.last_kind") or "unknown kind"
    size_raw = store.get_setting("backup.last_size_bytes")
    size = (
        f"{int(size_raw) / 1024**3:.1f} GiB" if size_raw and size_raw.isdigit() else "?"
    )
    try:
        last = datetime.fromisoformat(raw.strip())
    except ValueError:
        return [
            ConditionFinding(
                key="backup-stale",
                detail=(
                    f"app_state backup.last_run_at is unparseable ({raw!r}), so "
                    "backup freshness cannot be judged — check what the DB "
                    "node's backup scripts stamped"
                ),
            )
        ]
    if last.tzinfo is None:
        last = last.replace(tzinfo=UTC)
    age_h = (datetime.now(UTC) - last).total_seconds() / 3600.0
    if age_h <= threshold_h:
        return []
    return [
        ConditionFinding(
            key="backup-stale",
            detail=(
                f"last completed Postgres backup was {age_h:.0f}h ago "
                f"({raw}; {kind}, {size}; threshold {threshold_h:g}h) — the "
                "nightly run was skipped by its free-space guard or failed; "
                "read the backup log on the DB node (backup-pg.log) and free "
                "space on the backup volume"
            ),
        )
    ]


#: The DB-node backup legs that stamp the failure contract, named by the
#: ``backup.last_kind`` value each writes. The writers are the templates
#: (``deploy/roles/backups/templates/pg_backup.sh.j2`` /
#: ``pg_backup_dir.sh.j2``); ``precis.handlers.job`` mirrors this tuple for
#: the /facts failure lines.
_BACKUP_LEG_KINDS = ("pg-dump-tar-zst", "pg-dump-dir")


def _probe_backup_failed(store: Store) -> list[ConditionFinding]:
    """A DB-node backup leg's last run failed and it has not completed since
    (gr814304).

    Each nightly leg's EXIT trap stamps ``app_state``
    ``backup.<kind>.failed_at`` / ``.error`` on any non-zero exit — pg_dump
    dying on a full disk, the free-space guard's skip, a failed NAS
    archive/rsync — and the leg's next completed run deletes the keys, so a
    key's presence means "this leg is down" and the alert auto-closes on
    that leg's next success. This is the same-morning signal
    ``backup-stale`` cannot give: with two legs stamping the shared
    ``backup.last_run_at`` nightly, one leg failing (3 nights in 13) never
    moved the shared stamp past its 36 h threshold.
    """
    out: list[ConditionFinding] = []
    for kind in _BACKUP_LEG_KINDS:
        failed_at = store.get_setting(f"backup.{kind}.failed_at")
        if failed_at is None:
            continue
        error = store.get_setting(f"backup.{kind}.error") or "no error recorded"
        out.append(
            ConditionFinding(
                key=f"backup-failed:{kind}",
                detail=(
                    f"the {kind} nightly Postgres backup leg failed at "
                    f"{failed_at} ({error}) and has not completed since — "
                    "read the backup log on the DB node (backup-pg.log / "
                    "backup-pg-dir.log) and free space on the backup volume"
                ),
            )
        )
    return out


#: ``external_rate_limits`` provider -> the ``ref_events.source`` of the
#: fetch_oa leg that must take a token from it before every call.
_LIMITER_FETCHERS: dict[str, str] = {
    "unpaywall": "fetcher:unpaywall",
    "openalex": "fetcher:openalex",
    "arxiv": "fetcher:arxiv",
    "crossref": "fetcher:crossref",
    "s2": "fetcher:s2",
    "core": "fetcher:core",
    "europepmc": "fetcher:europepmc",
    "openalex-content": "fetcher:openalex_content",
}

#: Events that prove the leg actually called out (``no_oa_version`` /
#: ``circuit_open`` / ``provider_wait`` can happen without a request).
_LIMITER_TRAFFIC_EVENTS = ("fetch_ok", "fetch_failed", "api_error")

_LIMITER_BYPASS_SQL = """
SELECT l.provider, l.last_refill, t.n
  FROM external_rate_limits l
  JOIN (SELECT source, count(*) AS n
          FROM ref_events
         WHERE ts > now() - interval '24 hours'
           AND event = ANY(%(events)s)
         GROUP BY source) t
    ON t.source = (%(fetchers)s::jsonb ->> l.provider)
 WHERE l.last_refill < now() - interval '24 hours'
"""

#: S1 variant: "last consumed" = the later of the token-lane's
#: ``last_refill`` and the rate-less ``last_used_at`` touch.
_LIMITER_BYPASS_SQL_S1 = _LIMITER_BYPASS_SQL.replace(
    "l.last_refill < now() - interval '24 hours'",
    "GREATEST(l.last_refill, COALESCE(l.last_used_at, l.last_refill)) "
    "< now() - interval '24 hours'",
)


def _probe_limiter_bypassed(store: Store) -> list[ConditionFinding]:
    """A fetcher is calling its provider but the provider's shared limiter
    row has not been consumed in 24h: the limiter is failing open silently
    (gr503435 — a scrubbed DSN made ``rate_limit`` see no database_url), so
    politeness and the daily quota are not in force."""
    import json

    from precis.utils import rate_limit

    with store.pool.connection() as conn:
        sql = (
            _LIMITER_BYPASS_SQL_S1
            if rate_limit.s1_columns_present(conn)
            else _LIMITER_BYPASS_SQL
        )
        rows = conn.execute(
            sql,
            {
                "events": list(_LIMITER_TRAFFIC_EVENTS),
                "fetchers": json.dumps(_LIMITER_FETCHERS),
            },
        ).fetchall()
    return [
        ConditionFinding(
            key=f"limiter-bypassed:{provider}",
            detail=(
                f"{n} {_LIMITER_FETCHERS[str(provider)]} call events in 24h but "
                f"external_rate_limits[{provider}] last consumed {last_refill:%Y-%m-%d %H:%MZ} "
                "- the limiter is failing open (check the worker's database_url "
                "/ PRECIS_RATE_LIMIT and its 'runs unpaced' WARNING)"
            ),
        )
        for provider, last_refill, n in rows
    ]


def _probe_limiter_host_cap(store: Store) -> list[ConditionFinding]:
    """The ``host:<netloc>`` limiter rows are at their seeding cap and none
    is idle enough to evict (gr507345): every host first seen from now on
    gets no row, so ``rate_limit.acquire`` fails open and the host runs
    unpaced — no politeness, no Retry-After sharing — with only a once-an-
    hour worker WARNING to show for it. Green while there is room, or
    while the eviction can make room."""
    from precis.utils import rate_limit

    with store.pool.connection() as conn:
        occupancy_sql = (
            rate_limit.HOST_ROW_OCCUPANCY_SQL_S1
            if rate_limit.s1_columns_present(conn)
            else rate_limit.HOST_ROW_OCCUPANCY_SQL
        )
        row = conn.execute(
            occupancy_sql,
            {"idle_s": float(rate_limit.HOST_ROW_IDLE_EVICT_S)},
        ).fetchone()
    if row is None:
        return []
    n, idle = int(row[0]), int(row[1])
    cap = rate_limit.MAX_SEEDED_HOST_ROWS
    if n < cap or idle > 0:
        return []
    return [
        ConditionFinding(
            key="limiter-cap-full",
            detail=(
                f"external_rate_limits holds {n}/{cap} host: rows and none is "
                f"idle over {rate_limit.HOST_ROW_IDLE_EVICT_S // 3600}h — a host "
                "first seen now gets no limiter row and runs unpaced (raise "
                "rate_limit.MAX_SEEDED_HOST_ROWS or shorten HOST_ROW_IDLE_EVICT_S)"
            ),
        )
    ]


_LIMITER_REFUSING_SQL = """
WITH cur AS (
  SELECT provider, last_refused_at,
         CASE WHEN day_start < CURRENT_DATE THEN 0 ELSE refused_today END
           AS refused_now,
         CASE WHEN day_start < CURRENT_DATE THEN 0 ELSE day_used END
           AS used_now
    FROM external_rate_limits
)
SELECT provider, refused_now, used_now, last_refused_at
  FROM cur
 WHERE refused_now >= %(min_refusals)s
   AND refused_now > %(max_fraction)s * (used_now + refused_now)
   AND last_refused_at > now() - make_interval(secs => %(recent_s)s)
 ORDER BY refused_now DESC, provider
"""


def _probe_limiter_refusing(store: Store) -> list[ConditionFinding]:
    """A provider row refusing past the daily floor is
    demand the shared limiter could not admit — a starved token bucket, a
    spent daily cap, a full ``llm-api`` slot hold, or a live Retry-After
    park (every counted refusal writes ``refused_today``/
    ``last_refused_at``). The refusals must also be the majority of the
    day's demand: a deliberately tight cap (crossref's 1 rps is a
    ruling) sheds a routine overflow drip — dozens refused against
    thousands granted — that is the cap working, not a stuck lane
    (gr517747). Both counters read through the ``day_start`` rollover
    the writers apply, so a row untouched since yesterday counts as 0.
    The recency arm keeps a morning burst from holding the check red
    all day. Green on a pre-S1 schema (the columns don't exist yet)."""
    from precis.utils import rate_limit

    min_refusals = int(_env_f("PRECIS_COND_LIMITER_REFUSALS_MIN", 25))
    max_fraction = _env_f("PRECIS_COND_LIMITER_REFUSAL_FRACTION", 0.5)
    recent_s = _env_f("PRECIS_COND_LIMITER_REFUSAL_RECENT_S", 2 * 3600.0)
    with store.pool.connection() as conn:
        if not rate_limit.s1_columns_present(conn):
            return []
        rows = conn.execute(
            _LIMITER_REFUSING_SQL,
            {
                "min_refusals": min_refusals,
                "max_fraction": max_fraction,
                "recent_s": recent_s,
            },
        ).fetchall()
    return [
        ConditionFinding(
            key=f"limiter-refusing:{provider}",
            detail=(
                f"external_rate_limits[{provider}] refused {int(n)} of "
                f"{int(n) + int(used)} call(s) today "
                f"(last {last:%Y-%m-%d %H:%MZ}) — the shared limiter "
                "could not admit most of the demand: the bucket, daily "
                "cap, or llm-api hold is undersized, or a caller is "
                "looping (the worker's rate-limited WARNING names the "
                "reason)"
            ),
        )
        for provider, n, used, last in rows
    ]


#: ``app_settings`` key ``scripts/deploy`` refreshes after every green
#: deploy: JSON ``{"sha": <deployed sha>, "at": <isoZ>, "covered":
#: [<host>, …], "skipped": {<host>: <sha it still runs>}}``. Host names
#: only — never an address (the repo is public).
_DEPLOY_LEDGER_KEY = "deploy.fleet"

#: While a deploy runs, ``scripts/deploy`` merges ``"deploying":
#: {"sha": <target>, "at": <isoZ>}`` into the same row so a host already
#: restarted onto the in-flight target does not read as behind in the gap
#: before the success write lands (gr536349). The success write replaces
#: the whole value, dropping the field; a deploy that dies mid-run leaves
#: a stale marker behind, which stops counting after this many minutes.
_DEPLOY_IN_FLIGHT_MAX_MIN = 30

#: A host heartbeating within this window counts as live for the coverage
#: question — generous on purpose: an hourly eval that caught a host
#: mid-bounce would otherwise drop and re-fire the alert every deploy.
_DEPLOY_FLEET_FRESH_MIN = 60

_DEPLOY_FLEET_SQL = """
SELECT host, meta->>'code_sha' AS code_sha, meta->'boot_ids' AS boot_ids
  FROM host_heartbeat
 WHERE ts > now() - make_interval(mins => %(fresh_min)s)
   AND (meta->>'ephemeral') IS DISTINCT FROM 'true'
   AND host !~ '^[0-9a-f]{12}$'
 ORDER BY host
"""

#: ``meta.code_sha`` shapes worth comparing (a full sha or "unknown"/absent
#: — anything else is an unidentifiable build the lag arm can't judge).
_DEPLOY_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

#: The builder lane's unit/process name — roles/precis_builder_host renders
#: ``PRECIS_PROCESS=precis-worker-builder`` into the worker-builder unit, so
#: a managed builder user's own heartbeat writes its ``meta.boot_ids`` (and
#: activity/code_sha_by_process) under exactly this key. Evidence that a
#: beat host is a builder slot, never just a name that dash-extends a host.
_BUILDER_UNIT = "precis-worker-builder"


def _builder_slot_base(host: str, covered: set[str], boot_ids: Any) -> str | None:
    """The covered base host behind a managed builder lane's ``<host>-<user>``
    beat (gr695674), or ``None`` when the beat is not such a slot.

    A managed builder user (``precis_builder_user`` != ``deploy``) runs its
    own heartbeat under ``<base>-<user>`` — e.g. ``maple-coder`` — while
    the deploy that refreshes its venv reaches it through the BASE host's
    group (20i rides every redeploy, untagged), so the ledger's ``covered``
    list names the base only. That slot is deploy-covered in substance; it
    must not fire ``deploy-uncovered`` (gr708881). The ``boot_ids`` evidence
    keeps an unrelated host that happens to dash-extend a covered name from
    riding that host's coverage, and an ambiguous prefix — zero or two
    covered dash-prefixes — stays uncovered: the probe flags rather than
    guesses.
    """
    if _BUILDER_UNIT not in (boot_ids if isinstance(boot_ids, dict) else {}):
        return None
    bases = [c for c in covered if host.startswith(c + "-")]
    return bases[0] if len(bases) == 1 else None


def _probe_deploy_fleet(store: Store) -> list[ConditionFinding]:
    """gr507870 — diff the deploy-published fleet ledger against live
    heartbeats. Two finding shapes under one rule:

    * ``deploy-uncovered:<host>`` — a live host in no deploy group.
      Deploys never reach it; it keeps serving the last sha it got.
      A managed builder lane's ``<base>-<user>`` beat (gr695674) is not
      one: its base's group deploys it (20i), so a slot with covered-base
      evidence — the builder unit's ``boot_ids`` key and exactly one
      covered dash-prefix — is covered, not a finding (gr708881).
    * ``deploy-behind:<host>`` — a covered host whose ``meta.code_sha``
      (heartbeat.py's served-commit stamp) is not the deployed sha.

    A host serving the ledger's ``deploying.sha`` — the target of a deploy
    still in flight — counts as current too: hosts restart onto it before
    the success write moves ``sha`` (gr536349). The field expires after
    ``_DEPLOY_IN_FLIGHT_MAX_MIN`` so a dead deploy's stale marker re-arms
    the check.

    * ``deploy-ledger:stale`` — every covered host serves one sha that is
      not the ledger's: the ledger is the stale side, so one finding
      replaces the per-host ``deploy-behind`` set. Mixed hosts (or any
      recorded skip) keep the per-host findings.

    Both need the ledger: written by ``scripts/deploy`` at each success
    marker because the overlay's group membership never leaves the deploy
    machine. ``deploy-ledger:unpublished`` fires while no deploy has
    written one yet (a missing row means this check is blind, which is
    itself the gr507870 shape). An unreadable payload is
    ``deploy-ledger:invalid``.
    """
    fresh_min = int(
        _env_f("PRECIS_COND_DEPLOY_FLEET_FRESH_MIN", _DEPLOY_FLEET_FRESH_MIN)
    )
    in_flight_min = _env_f(
        "PRECIS_COND_DEPLOY_IN_FLIGHT_MAX_MIN", _DEPLOY_IN_FLIGHT_MAX_MIN
    )
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = %s", (_DEPLOY_LEDGER_KEY,)
        ).fetchone()
        beats = conn.execute(_DEPLOY_FLEET_SQL, {"fresh_min": fresh_min}).fetchall()
    if row is None:
        return [
            ConditionFinding(
                key="deploy-ledger:unpublished",
                detail=(
                    "no deploy fleet ledger on record (app_settings."
                    f"{_DEPLOY_LEDGER_KEY} — a successful scripts/deploy "
                    "writes it); host↔deploy-group coverage is unjudgeable "
                    "until the next deploy publishes"
                ),
            )
        ]
    import json

    try:
        ledger = json.loads(str(row[0]))
        assert isinstance(ledger, dict)
        covered = ledger.get("covered")
        assert isinstance(covered, list) and all(isinstance(h, str) for h in covered)
    except (json.JSONDecodeError, AssertionError):
        return [
            ConditionFinding(
                key="deploy-ledger:invalid",
                detail=(
                    f"app_settings.{_DEPLOY_LEDGER_KEY} is not the expected "
                    "{'sha', 'covered': [host…]} payload — re-run a deploy "
                    "or inspect the row"
                ),
            )
        ]
    covered_set = {str(h) for h in covered}
    deployed_sha = ledger.get("sha")
    deployed_sha = (
        str(deployed_sha)
        if isinstance(deployed_sha, str) and _DEPLOY_SHA_RE.match(deployed_sha)
        else None
    )
    skipped = ledger.get("skipped")
    skipped_set = {str(h) for h in skipped} if isinstance(skipped, dict) else set()
    deploying = ledger.get("deploying")
    deploying_sha = None
    if isinstance(deploying, dict):
        d_sha = deploying.get("sha")
        d_at = deploying.get("at")
        if (
            isinstance(d_sha, str)
            and _DEPLOY_SHA_RE.match(d_sha)
            and isinstance(d_at, str)
        ):
            try:
                age_s = (
                    datetime.now(UTC) - datetime.fromisoformat(d_at)
                ).total_seconds()
            except ValueError:
                age_s = in_flight_min * 60
            if age_s < in_flight_min * 60:
                deploying_sha = d_sha
    out: list[ConditionFinding] = []
    covered_shas = {
        str(c) if isinstance(c, str) and _DEPLOY_SHA_RE.match(c) else None
        for h, c, _b in beats
        if str(h) in covered_set
    }
    lone_sha = next(iter(covered_shas)) if len(covered_shas) == 1 else None
    ledger_stale = bool(
        deployed_sha
        and lone_sha
        and lone_sha != deployed_sha
        and lone_sha != deploying_sha
        and not skipped_set
    )
    if ledger_stale:
        assert deployed_sha and lone_sha
        out.append(
            ConditionFinding(
                key="deploy-ledger:stale",
                detail=(
                    f"every covered host serves {lone_sha[:12]} but the "
                    f"ledger records {deployed_sha[:12]} — the ledger is the "
                    "stale side (a deploy succeeded without publishing it); "
                    "re-run the publish step rather than chasing hosts"
                ),
            )
        )
    for host, code_sha, boot_ids in beats:
        host = str(host)
        base = (
            host
            if host in covered_set
            else _builder_slot_base(host, covered_set, boot_ids)
        )
        if base is None:
            out.append(
                ConditionFinding(
                    key=f"deploy-uncovered:{host}",
                    detail=(
                        f"{host} heartbeats but the overlay puts it in no "
                        "deploy group — every deploy silently skips it and "
                        "it keeps serving the last sha it ever got "
                        "(gr507870: re-add it to a deploy group, or retire "
                        "the host's daemons)"
                    ),
                )
            )
            continue
        if (
            not ledger_stale
            and deployed_sha
            and isinstance(code_sha, str)
            and _DEPLOY_SHA_RE.match(code_sha)
            and code_sha != deployed_sha
            and code_sha != deploying_sha
        ):
            skipped_note = (
                " (the deploy recorded it skipped — it still runs the pre-deploy sha)"
                if base in skipped_set
                else ""
            )
            in_flight_note = (
                f"; a deploy to {deploying_sha[:12]} is in flight and it serves neither"
                if deploying_sha
                else ""
            )
            out.append(
                ConditionFinding(
                    key=f"deploy-behind:{host}",
                    detail=(
                        f"{host} serves {code_sha[:12]} but the deployed "
                        f"release is {deployed_sha[:12]}{skipped_note}"
                        f"{in_flight_note} — "
                        "running stale code behind a fleet it was left out of"
                    ),
                )
            )
    return out


#: A gap past ~2 beats (~2 min at the per-minute cadence) breaks a
#: "consecutive beats" run — otherwise a dark scrape glues two ordinary
#: bursts into one sustained one.
_MAX_BEAT_GAP_S = 150.0

_SERVING_PRESSURE_SQL = """
SELECT host, ts, serving_running, serving_queued, serving_kv_usage,
       serving_retractions_total, swap_in_pages_total
  FROM host_heartbeat_log
 WHERE ts > now() - make_interval(secs => %(lookback_s)s)
   AND (serving_running IS NOT NULL
        OR serving_queued IS NOT NULL
        OR serving_kv_usage IS NOT NULL
        OR serving_retractions_total IS NOT NULL
        OR swap_in_pages_total IS NOT NULL)
 ORDER BY host, ts
"""


#: Second-identity suffixes: a box's coder user's worker heartbeats under
#: ``<base>-<suffix>`` (the managed builder lane, gr695674) while the base
#: identity also beats. ``host_heartbeat_log`` carries no machine id, so
#: this naming convention is the only box key — both identities write the
#: same box-level swap counter and the same local serving endpoint's gauges
#: (gr744018).
_SECOND_IDENTITY_SUFFIXES = ("coder",)


def _serving_box_base(host: str, present: set[str]) -> str:
    """The box identity a heartbeating ``host`` reports for: its base when
    it is ``<base>-<suffix>`` and the base also beats in the window, else
    itself (a suffixed identity alone keeps its own key)."""
    for suffix in _SECOND_IDENTITY_SUFFIXES:
        tail = "-" + suffix
        if host.endswith(tail) and host[: -len(tail)] in present:
            return host[: -len(tail)]
    return host


def _probe_local_serving_pressure(store: Store) -> list[ConditionFinding]:
    """llm-lane-scheduler S0: sustained local-serving pressure on a host —
    sustained KV-cache use over threshold, retractions held > 0, or host
    swap-in rising for N beats (one beat ≈ one minute). Reads the
    ``serving_*``/``swap_in_pages_total`` columns the heartbeat scrape
    writes. Swap-in counts only on a host with a successful serving
    scrape in the window — any Linux worker can swap; only a serving
    box's swap is *serving* pressure. ``serving_retractions_total`` is a
    GAUGE despite the name (SGLang ``num_retracted_reqs``, requests
    currently retracted) — it fires on the level; swap-in is the one
    monotonic counter, deltas clamped at zero so a restart reads as
    "rebased", not negative. Runs break on a scrape gap past
    ``_MAX_BEAT_GAP_S``.

    One finding per physical box: a second worker identity on the same box
    (``<base>-<suffix>`` in ``_SECOND_IDENTITY_SUFFIXES``, base also
    beating in the window) writes the same box-level metrics, so it is
    aliased onto the base — signals are read from the base identity's one
    beat series (never interleaved) and the key is
    ``local-serving-pressure:<base>``. A suffixed identity with no base in
    the window keeps its own key (gr744018).

    Thresholds (env-tunable): KV >= ``PRECIS_COND_SERVING_KV_MAX`` (0.90)
    or retractions > 0, each for ``PRECIS_COND_SERVING_SUSTAIN_MIN`` (5)
    consecutive beats, or swap-in rising for that many beats — over
    ``PRECIS_COND_SERVING_LOOKBACK_MIN`` (60, matching the hourly lane).
    """
    lookback_min = _env_f("PRECIS_COND_SERVING_LOOKBACK_MIN", 60.0)
    kv_max = _env_f("PRECIS_COND_SERVING_KV_MAX", 0.90)
    sustain = int(_env_f("PRECIS_COND_SERVING_SUSTAIN_MIN", 5.0))
    with store.pool.connection() as conn:
        rows = conn.execute(
            _SERVING_PRESSURE_SQL, {"lookback_s": lookback_min * 60.0}
        ).fetchall()

    # (ts, served, kv, retractions, swap)
    by_host: dict[str, list[tuple]] = defaultdict(list)
    for host, ts, running, queued, kv, retractions, swap in rows:
        served = any(v is not None for v in (running, queued, kv, retractions))
        by_host[str(host)].append((ts, served, kv, retractions, swap))

    aliases: dict[str, list[str]] = defaultdict(list)
    aliased: set[str] = set()
    for ident in sorted(by_host):
        base = _serving_box_base(ident, set(by_host))
        if base != ident:
            aliases[base].append(ident)
            aliased.add(ident)

    findings: list[ConditionFinding] = []
    for host, beats in sorted(by_host.items()):
        if host in aliased:
            continue
        signals: list[str] = []
        served_in_window = any(served for _, served, *_ in beats)

        prev_ts: datetime | None = None
        run = longest = 0
        for ts, _, kv, _, _ in beats:
            if prev_ts is not None and (ts - prev_ts).total_seconds() > _MAX_BEAT_GAP_S:
                run = 0
            prev_ts = ts
            run = run + 1 if kv is not None and kv >= kv_max else 0
            longest = max(longest, run)
        if longest >= sustain:
            signals.append(f"KV usage >= {kv_max:.0%} for {longest} consecutive beats")

        prev_ts = None
        run = longest = 0
        for ts, _, _, r, _ in beats:
            if prev_ts is not None and (ts - prev_ts).total_seconds() > _MAX_BEAT_GAP_S:
                run = 0
            prev_ts = ts
            run = run + 1 if r is not None and r > 0 else 0
            longest = max(longest, run)
        if longest >= sustain:
            signals.append(f"retractions > 0 for {longest} consecutive beats")

        if served_in_window:
            prev_ts = None
            prev = None
            run = longest = 0
            for ts, _, _, _, s in beats:
                if s is None or (
                    prev_ts is not None
                    and (ts - prev_ts).total_seconds() > _MAX_BEAT_GAP_S
                ):
                    prev_ts = ts
                    prev = None
                    run = 0
                    continue
                prev_ts = ts
                run = run + 1 if prev is not None and float(s) > prev else 0
                longest = max(longest, run)
                prev = float(s)
            if longest >= sustain:
                signals.append(f"host swap-in rising for {longest} consecutive beats")

        if signals:
            last_ts = beats[-1][0]
            also = (
                f" (also beating as {', '.join(aliases[host])} — same box, aliased)"
                if aliases.get(host)
                else ""
            )
            findings.append(
                ConditionFinding(
                    key=f"local-serving-pressure:{host}",
                    detail=(
                        f"{host}{also}: {'; '.join(signals)} in the last "
                        f"{lookback_min:.0f} min (last beat "
                        f"{last_ts:%Y-%m-%d %H:%MZ}) — KV thrash / unified-"
                        "memory pressure on the serving box"
                    ),
                )
            )
    return findings


def _probe_llm_tier_regression(store: Store) -> list[ConditionFinding]:
    """gr595546: a ladder offering's weekly gold-set pass rate dropped
    against the last recorded run — model, wire or provider drift (a
    provider silently swapping the model behind an id reads the same).

    Reads ``app_settings['llm_tier_regression:last']`` written by the
    weekly ``llm_tier_regression`` cadence: ``offerings`` holds the
    current run, ``history[-1]`` the previous — the probe compares them,
    so the one row is the whole signal and the comparison survives a
    probe running between weekly fires. The recorded rate is passed over
    *attempted* tasks — errored tasks count against it (td663780), so a
    partial outage (some tasks erroring, the rest still passing) reads
    as the drop it is rather than re-normalising to 100%. A ``None``
    rate is a void run (nothing scored — every task errored or skipped):
    scored→void fires as "went dark" (a broken provider/transport path
    is a regression signal), void→void stays quiet (a consistently dark
    lane is not news), void→scored is the recovery that lets the
    per-instance key auto-close. New rungs have no baseline — no
    finding; a removed rung's key just stops firing. Drop floor:
    ``PRECIS_COND_TIER_REGRESSION_DROP`` (0.05 — "a few points" on the
    0..1 rate).
    """
    import json

    from precis.workers.tier_regression import LAST_SCORE_KEY

    drop = _env_f("PRECIS_COND_TIER_REGRESSION_DROP", 0.05)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = %s", (LAST_SCORE_KEY,)
        ).fetchone()
    if not row:
        return []
    try:
        doc = json.loads(str(row[0]))
    except ValueError:
        return []
    if not isinstance(doc, dict):
        return []
    history = doc.get("history")
    prev = history[-1] if isinstance(history, list) and history else None
    if not isinstance(prev, dict):
        return []  # first recorded run — nothing to regress against
    prev_offerings = prev.get("offerings")
    cur_offerings = doc.get("offerings")
    if not isinstance(prev_offerings, dict) or not isinstance(cur_offerings, dict):
        return []

    findings: list[ConditionFinding] = []
    for key in sorted(cur_offerings):
        cur = cur_offerings.get(key)
        old = prev_offerings.get(key)
        if not isinstance(cur, dict) or not isinstance(old, dict):
            continue
        old_rate = old.get("rate")
        cur_rate = cur.get("rate")
        model, rung_name, tier_name = (
            cur.get("model"),
            cur.get("rung", "?"),
            cur.get("tier", "?"),
        )
        fkey = f"llm-tier-regression:{key}"
        errors = cur.get("errors") or 0
        attempted = cur.get("attempted")
        if not isinstance(attempted, int):
            attempted = (cur.get("scored") or 0) + errors
        if isinstance(cur_rate, int | float) and isinstance(old_rate, int | float):
            if old_rate - cur_rate > drop:
                err_note = f", {errors} errored" if errors else ""
                findings.append(
                    ConditionFinding(
                        key=fkey,
                        detail=(
                            f"{tier_name}/{rung_name} ({model}): pass rate "
                            f"{old_rate:.0%} → {cur_rate:.0%} on the weekly "
                            f"gold set ({cur.get('passed', '?')}/"
                            f"{attempted} passed{err_note}) — model, "
                            "wire or provider drift"
                        ),
                    )
                )
        elif cur_rate is None and isinstance(old_rate, int | float):
            why = (
                f"every task errored ({errors} errors)"
                if errors
                else "no task was scored"
            )
            findings.append(
                ConditionFinding(
                    key=fkey,
                    detail=(
                        f"{tier_name}/{rung_name} ({model}): {why} this "
                        f"run (was {old_rate:.0%} last run) — offering "
                        "went dark"
                    ),
                )
            )
    return findings


CONDITIONS: tuple[Condition, ...] = (
    Condition("limiter-bypassed", "warn", _probe_limiter_bypassed),
    Condition("limiter-cap-full", "warn", _probe_limiter_host_cap),
    Condition("limiter-refusing", "warn", _probe_limiter_refusing),
    Condition("local-serving-pressure", "warn", _probe_local_serving_pressure),
    Condition("llm-tier-regression", "warn", _probe_llm_tier_regression),
    Condition("analysis-stale", "warn", _probe_analysis_stale),
    Condition("backup-stale", "warn", _probe_backup_stale),
    Condition("backup-failed", "warn", _probe_backup_failed),
    Condition("pass-dead-on-host", "warn", _probe_pass_dead),
    Condition("rescue-pass-cadence", "warn", _probe_rescue_cadence),
    Condition("quest-tick-stalled", "warn", _probe_quest_tick_stalled),
    Condition("pass-wedged", "warn", _probe_pass_wedged),
    Condition("llm-degraded", "warn", _probe_llm_degraded),
    Condition("agent-ticks-toolless", "warn", _probe_toolless_agent_spend),
    Condition("dead-generation-claims", "warn", _probe_dead_generation_claims),
    Condition("settings-env-shadowed", "info", _probe_settings_env_shadowed),
    Condition("deploy-fleet-coverage", "warn", _probe_deploy_fleet),
)


# ── evaluation (hourly lane entrypoint) ──────────────────────────────────


def run_condition_checks(
    store: Store, *, conditions: tuple[Condition, ...] | None = None
) -> tuple[list[CheckResult], list[ConditionFinding]]:
    """Evaluate the registry → digest-shaped checks + the raw findings.

    Green condition → one ``ok`` row (digest greens table); each fired
    instance → one ``stale`` row named by its finding key (per-instance
    alert lifecycle); broken probe → one ``unknown`` row (never a false
    alarm — the digest discipline).
    """
    checks: list[CheckResult] = []
    findings: list[ConditionFinding] = []
    for cond in conditions if conditions is not None else CONDITIONS:
        try:
            fired = cond.probe(store)
        except Exception:
            log.warning("conditions: probe %s raised", cond.name, exc_info=True)
            checks.append(
                CheckResult(
                    group=_GROUP,
                    name=cond.name,
                    status="unknown",
                    detail="probe failed (see worker log)",
                    severity=cond.severity,
                )
            )
            continue
        if not fired:
            checks.append(
                CheckResult(
                    group=_GROUP,
                    name=cond.name,
                    status="ok",
                    detail=cond.detail_green or "clear",
                    severity=cond.severity,
                )
            )
            continue
        findings.extend(fired)
        checks.extend(
            CheckResult(
                group=_GROUP,
                name=f.key,
                status="stale",
                detail=f.detail,
                severity=cond.severity,
            )
            for f in fired
        )
    return checks, findings


# ── the heal arm ─────────────────────────────────────────────────────────

RESTART_ONCE_ENABLED_ENV = "PRECIS_RESTART_ONCE_ENABLED"

#: process name → the exact unit the sudoers grant covers. Only listed
#: processes are healable; anything else is report-only by construction.
_RESTARTABLE_UNITS = {"precis-worker": "com.precis.worker"}


def _host_platform(store: Store, host: str) -> str:
    """``Darwin`` / ``Linux`` from the host's own heartbeat (defaults to
    Darwin — the fleet majority — when unadvertised)."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta->>'platform' FROM host_heartbeat WHERE host = %s", (host,)
        ).fetchone()
    return str(row[0]) if row and row[0] else "Darwin"


def _restart_worker_cmd(host: str, platform: str) -> list[str]:
    """The ONE vetted remote restart — must stay byte-aligned with the
    sudoers grant redeploy-precis.yml provisions (scoped to exactly this
    command; anything else prompts for a password and fails BatchMode)."""
    ssh = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        f"deploy@{host}",
    ]
    if platform.lower().startswith("darwin"):
        return [
            *ssh,
            "sudo",
            "/bin/launchctl",
            "kickstart",
            "-k",
            "system/com.precis.worker",
        ]
    return [*ssh, "sudo", "/usr/bin/systemctl", "restart", "precis-worker"]


def _run_restart(cmd: list[str]) -> bool:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("conditions: restart-once ssh failed: %s", exc)
        return False
    if proc.returncode != 0:
        log.warning(
            "conditions: restart-once rc=%d stderr=%s",
            proc.returncode,
            proc.stderr.decode("utf-8", "replace")[-500:],
        )
    return proc.returncode == 0


def run_condition_heals(
    store: Store,
    findings: list[ConditionFinding],
    *,
    runner: Callable[[list[str]], bool] = _run_restart,
) -> int:
    """Execute the whitelisted heal arm for fired findings (restart-once).

    Dark unless ``PRECIS_RESTART_ONCE_ENABLED=1``. One bounded_heal key
    per (host, process) — two findings against the same worker share one
    budget. ``cap=1``: one autonomous bounce per incident, then the gripe.
    Returns the number of successful heal actions. Never raises.
    """
    if os.environ.get(RESTART_ONCE_ENABLED_ENV, "") != "1":
        return 0
    healed = 0
    seen: set[str] = set()
    for f in findings:
        h = f.heal
        if h is None or h.action != "restart-worker":
            continue
        if h.process not in _RESTARTABLE_UNITS:
            continue
        key = f"restart-worker:{h.host}:{h.process}"
        if key in seen:
            continue
        seen.add(key)
        try:
            # Findings can predate a role change. Recheck before consuming
            # the heal budget, including findings from stale activity maps.
            if (h.host, h.process) in _parked_workers(store):
                continue
            platform = _host_platform(store, h.host)
            cmd = _restart_worker_cmd(h.host, platform)
            spec = HealSpec(
                key=key,
                cap=1,
                base_cooldown_s=3600.0,
                title=f"worker on {h.host} needed a restart and the one "
                "autonomous bounce is spent",
                detail=f.detail,
            )
            outcome = run_bounded_heal(store, spec, partial(runner, cmd))
            log.warning("conditions: heal %s -> %s", key, outcome)
            if outcome == "healed":
                healed += 1
        except Exception:
            log.warning("conditions: heal %s errored", key, exc_info=True)
    return healed


__all__ = [
    "CONDITIONS",
    "RESTART_ONCE_ENABLED_ENV",
    "Condition",
    "ConditionFinding",
    "HealRequest",
    "run_condition_checks",
    "run_condition_heals",
]
