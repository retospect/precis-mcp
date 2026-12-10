"""The alert failure-id registry — every rule ``raise_alert`` can emit.

``raise_alert`` dedups on ``(alert_source, fingerprint)`` and that pair
*is* the failure id — but until this module existed it was implicit:
f-string conventions scattered across a dozen producers, nothing
enumerable, nothing an agent could ask about by name. This is the
catalogue (`gr690110`; the model is
PCB DRC's stable rule id + located subject):

* a **rule** is a *source pattern* (``nursery:dead-worker``,
  ``review:empty:{reviewer}``) plus a *subject pattern* over the
  fingerprint (``dead-worker:{host}:{process}``; ``""`` for a singleton
  whose fingerprint is fixed); ``{name}`` marks a per-instance variable.
  The spelling ``<source>/<fingerprint>`` is the addressable id —
  sources never contain ``/`` (enforced in :func:`precis.alerts.raise_alert`),
  fingerprints may (``pass-dead:{host}/{process}/{handler}``,
  ``<host>:/``), so ``id.split("/", 1)`` round-trips.
* :func:`resolve` maps a concrete ``(source, fingerprint)`` to its rule
  by pattern match; ``raise_alert`` stamps the result as ``meta.rule_id``
  on every row it writes, so a raised alert carries its rule.
* ``service`` points at the owning :class:`~precis.workers.registry.ServiceSpec`
  by name — the agent read renders that spec's ``one_line`` /
  ``doc_skill`` / ``log_handler`` instead of this module carrying a
  second runbook pointer that could rot. ``triage`` is the one line
  "first thing to check"; it is required for every ``critical`` rule.
* ``budget`` is the window the condition is judged against (``"2h"``,
  ``"7d"``, ``"interval+margin"``), free text, because the producers'
  budgets are not all hours.
* ``hold`` marks a rule whose alerts stay open *by design* —
  informational one-shot notices (``plan_dispatch/plan-moot``) or alerts
  held open until a human reviews (``nursery:stale-halt``).
  ``health_digest``'s ``alert_backlog_rot`` check excludes their age from
  rot scoring (gr805156): their backlog is not an unowned response loop,
  it is dispositioned-by-design work.

Producers bind their ``source=`` to the registry rather than re-typing
the literal: ``RULES_BY_ID["<rule id>"].rule`` — a rename is a ``KeyError``
at import, not silent drift, and the key names the rule the site feeds.

Modelled on ``workers/registry.py`` (frozen slotted dataclass, a module
tuple plus a by-id dict). ``tests/test_alert_ids.py`` is the totality
gate: every ``raise_alert`` call site in ``src/`` must resolve to a
registered source pattern and every registered source must have a
raiser, and every fixed-name ``health_digest`` check must be pinned to a
registered subject — so a rename is a reviewed id change, never a silent
new failure plus a silent auto-resolve of the old one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

_VAR_RE = re.compile(r"\{[^{}]*\}")


@dataclass(frozen=True, slots=True)
class AlertRule:
    """One registered failure id (see module docstring for the fields)."""

    rule: str
    subject: str
    one_line: str
    severity: str
    service: str | None
    triage: str = ""
    budget: str = ""
    hold: bool = False

    @property
    def id(self) -> str:
        """The addressable ``<source>/<fingerprint>`` pattern."""
        return f"{self.rule}/{self.subject}" if self.subject else self.rule

    @property
    def is_singleton(self) -> bool:
        """``True`` when the id has no ``{var}`` — one concrete instance."""
        return not _VAR_RE.search(self.id)


def _watchdog(
    group: str,
    subject: str,
    one_line: str,
    *,
    budget: str,
    service: str | None,
    severity: str = "warn",
    triage: str = "",
) -> AlertRule:
    return AlertRule(
        f"watchdog:{group}", subject, one_line, severity, service, triage, budget
    )


def _nursery(
    category: str,
    subject: str,
    one_line: str,
    *,
    severity: str,
    service: str | None = "nursery",
    budget: str = "",
    triage: str = "",
    hold: bool = False,
) -> AlertRule:
    return AlertRule(
        f"nursery:{category}",
        subject,
        one_line,
        severity,
        service,
        triage,
        budget,
        hold,
    )


ALERT_RULES: tuple[AlertRule, ...] = (
    AlertRule(
        "graph_garden:detector_timeout",
        "{detector}",
        "Gardener detector repeatedly exceeds its deadline.",
        "warn",
        "graph_garden",
        triage="Inspect detector queries and scan bounds.",
        budget="3 consecutive attempted runs",
    ),
    AlertRule(
        "local-first:escalation",
        "{op}",
        "Local-first escalation rate exceeds 40% of helper calls.",
        "warn",
        None,
        triage="Inspect the op stats and consider switching its set off.",
        budget="24h; once per op/UTC day",
    ),
    # ── health_digest: curated Layer-1 outcome checks ──────────────────
    _watchdog(
        "ingest",
        "papers_ingested",
        "No new paper ref landed within budget.",
        budget="6h",
        service="watch",
    ),
    _watchdog(
        "ingest",
        "news",
        "No new news ref landed within budget.",
        budget="8h floor; follows live crons",
        service="news_poll",
    ),
    _watchdog(
        "ingest",
        "chunks_extracted",
        "A paper newer than the newest chunk has gone unextracted past budget.",
        budget="6h",
        service="watch",
    ),
    _watchdog(
        "discovery",
        "chunks_classified",
        "No role3 chunk classification within budget while the classify pass "
        "is enabled and has eligible chunks.",
        budget="12h",
        service="classify",
    ),
    _watchdog(
        "discovery",
        "embed",
        "Embed backlog non-empty and not draining past budget (idle-aware: "
        "0 pending is healthy whatever the last batch age).",
        budget="2h",
        service="embedder",
        triage=(
            "Read the check's detail: it names the first stuck stage "
            "(materializer → embed_batch jobs → job_inproc). An absent "
            "embedder process is NOT evidence — the service idle-unloads."
        ),
    ),
    _watchdog(
        "discovery",
        "chunk_keywords",
        "chunk_keywords backlog non-empty and not draining past budget (idle-aware).",
        budget="6h",
        service="chunk_keywords",
    ),
    _watchdog(
        "reading",
        "morning_brief_cast",
        "The morning briefing pass has not run within budget.",
        budget="26h",
        service="briefing",
    ),
    _watchdog(
        "reading",
        "cast_audio",
        "cast_audio has not narrated a cast within budget.",
        budget="26h floor; follows live crons",
        service="cast_audio",
    ),
    _watchdog(
        "reading",
        "card_forge",
        "No card_forge job completed within budget while cards were due.",
        budget="26h floor; follows live crons",
        service=None,
    ),
    _watchdog(
        "knowledge",
        "taproot_edges",
        "Eligible chase findings outstanding past budget with no new taproot "
        "evidence edge.",
        budget="6h",
        service="chase",
    ),
    _watchdog(
        "taproot",
        "claim_hub_dedup_index",
        "A live claim hub is missing the finding_body embedding claim dedup "
        "retrieves over.",
        budget="eval",
        service="hub_refine",
    ),
    _watchdog(
        "nanopub",
        "staged_candidates_fresh",
        "Staged nanopub candidates no longer pass the current mint gates.",
        budget="eval",
        service=None,
    ),
    _watchdog(
        "autonomy",
        "agent_jobs_completing",
        "Agent jobs were claimed in the window but none completed.",
        budget="6h",
        service="job_claude_inproc",
    ),
    _watchdog(
        "autonomy",
        "lanes_idle_beside_queue",
        "A job executor has queued work but claimed nothing for an hour.",
        budget="1h",
        service=None,
    ),
    _watchdog(
        "autonomy",
        "doctor_report_fresh",
        "The doctor tick has not written a report within twice its fresh window.",
        budget="2×FRESH_WINDOW",
        service=None,
    ),
    _watchdog(
        "infra",
        "hosts_alive",
        "A host heartbeat row has gone silent past the silence budget.",
        budget="15min",
        service="heartbeat",
    ),
    _watchdog(
        "infra",
        "tool_latency",
        "A tool verb/kind's p95 over the last hour exceeds its latency budget.",
        budget="15s p95 (per-kind overrides)",
        service=None,
    ),
    # The budget check's failure fan-out: one finding per breaching pair,
    # fingerprinted ``tool_latency/<verb>/<kind>``, so each pairing gets its
    # own alert and router-filed tracker gripe — a rotating chronic flap
    # (gr714018, gr728789) is tracked per pairing, never mixed into one
    # alert whose body only names whatever breached this hour.
    _watchdog(
        "infra",
        "tool_latency/{pair}",
        "One specific tool verb/kind pairing's p95 over the last hour "
        "exceeds its latency budget.",
        budget="15s p95 (per-kind overrides)",
        service=None,
    ),
    _watchdog(
        "infra",
        "frozen_write",
        "A process logged a write refused by the database (permission denied "
        "for a table) — on a copied database, a path still writing the frozen "
        "old layout.",
        budget="first occurrence",
        service=None,
    ),
    # One alert per refused table and logger (gr8888550: the heartbeat's
    # llm-card advertise wrote the frozen refs table once a minute for days,
    # seen only as a log line).
    _watchdog(
        "infra",
        "frozen_write/{table}/{logger}",
        "One logger's writes to one table are refused by the database "
        "(permission denied).",
        budget="first occurrence",
        service=None,
        triage=(
            "Not a grant gap when the table is an old content table: route the "
            "writer through core (mcp_dispatch_pg Content) on a copied database."
        ),
    ),
    _watchdog(
        "infra",
        "endpoint_dark",
        "A busy MCP client label had a recent gap of at least 30 minutes "
        "while other entry points kept calling.",
        budget="30min",
        service=None,
    ),
    _watchdog(
        "infra",
        "tool_latency_regressed",
        "A tool verb/kind's p95 over the last hour more than doubled against the past week.",
        budget="2x trailing-week p95",
        service=None,
        severity="info",
    ),
    _watchdog(
        "meta",
        "alert_backlog_rot",
        "Untracked, unacked open alerts older than 7 days — the response "
        "loop itself is rotting.",
        budget="7d",
        service="health_digest",
        severity="info",
    ),
    _watchdog(
        "deploy",
        "post_migration_steps",
        "A migration's out-of-transaction follow-up (VALIDATE CONSTRAINT, "
        "CONCURRENTLY index, backfill) has not run — schema works, degraded.",
        budget="per probe",
        service="health_digest",
        triage="`precis post-migration-check` lists the pending steps and "
        "the command that clears each.",
    ),
    # ── health_digest: derived checks ──────────────────────────────────
    _watchdog(
        "cadence",
        "{cadence}",
        "A scheduler_leases cadence is overdue past interval+margin.",
        budget="interval+margin (≥15min)",
        service="scheduler",
    ),
    _watchdog(
        "cadence",
        "{cadence}/never-seeded",
        "A registered cadence has no scheduler_leases row on any host — its "
        "eligibility gate may be false fleet-wide.",
        budget="eval",
        service="scheduler",
    ),
    _watchdog(
        "coherence",
        "{service}",
        "A registered PASS resolves enabled somewhere but logged nothing in "
        "24h — intended-on but silent.",
        budget="24h",
        service="health_digest",
    ),
    # ── health_digest: condition registry (workers/conditions.py) ──────
    _watchdog(
        "condition",
        "pass-dead:{host}/{process}/{handler}",
        "A pass that logged regularly on a live host has gone silent past its budget.",
        budget="PRECIS_PASS_DEAD_BUDGET_S",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "rescue-gap:{handler}",
        "A rescue handler has not run within budget while a live host has demand.",
        budget="per handler",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "quest-tick-stalled:{quest_id}",
        "A quest's live quest_tick loop is queued or past its at_time wake "
        "beyond the stall budget with no slice run.",
        budget="PRECIS_COND_QUEST_TICK_STALL_S",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "pass-wedged:{host}/{process}",
        "A live host's pass stopped completing cycles past the wedged budget.",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "llm-degraded:{model}/{transport}/{tier}",
        "An LLM route's recent failure ratio is over the degraded threshold.",
        budget="per probe",
        service="llm_reconcile",
    ),
    _watchdog(
        "condition",
        "agent-ticks-toolless",
        "Agent ticks are spending without calling a single precis tool.",
        budget="per probe",
        service="job_claude_inproc",
    ),
    _watchdog(
        "condition",
        "dead-gen-claims:{host}/{process}",
        "Claims held by a worker generation that is no longer alive, past the age budget.",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "settings-env-shadowed:{host}/{key}",
        "A host still sets an env var for a key that now resolves from app_settings (visibility, not a fault).",
        budget="per probe",
        service="health_digest",
        severity="info",
    ),
    _watchdog(
        "condition",
        "analysis-stale:{slug}/fi{ref_id}",
        "An analyzed-by link pins a design sha that cad_save has since moved.",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "backup-stale",
        "The nightly Postgres backup has not stamped a completion in 36h "
        "(skipped by its free-space guard, or failed).",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "backup-failed:{kind}",
        "A DB-node nightly Postgres backup leg's last run exited non-zero "
        "(full disk, free-space guard skip, or a failed archive/sync) and "
        "it has not completed since.",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "limiter-bypassed:{provider}",
        "A fetcher calls a provider but its external_rate_limits row has not "
        "been consumed in 24h (the limiter is failing open).",
        budget="24h",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "limiter-cap-full",
        "The host:<netloc> limiter rows are at their seeding cap with none idle "
        "enough to evict; hosts first seen now run unpaced.",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "limiter-refusing:{provider}",
        "A provider's limiter row refused calls past the daily floor — demand "
        "the shared limiter could not admit (starved bucket, spent quota, "
        "full llm-api hold, or a live park).",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "deploy-{kind}:{host}",
        "A heartbeating host is in no overlay deploy group (deploys silently "
        "skip it), serves a sha other than the deployed release, or the "
        "deploy fleet ledger itself is unpublished/invalid.",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "local-serving-pressure:{host}",
        "A serving host shows sustained KV usage over threshold, retraction "
        "ticks, or rising host swap-in in host_heartbeat_log.",
        budget="per probe",
        service="health_digest",
    ),
    _watchdog(
        "condition",
        "llm-tier-regression:{tier}/{rung}",
        "A ladder offering's weekly gold-set pass rate (passed over "
        "attempted — errors count) dropped against the last recorded "
        "run, or a previously-scored offering came back void — model, "
        "wire or provider drift (a silent model-id swap reads the same).",
        budget="per probe",
        service="health_digest",
    ),
    # ── nursery detectors (workers/nursery.py) ─────────────────────────
    _nursery(
        "spin-loop",
        "spin-loop:{ref_id}",
        "One (ref, source) produced > 200 ref_events in 24h.",
        severity="warn",
    ),
    _nursery(
        "plan-tick-spin",
        "plan-tick-spin:{ref_id}",
        "A planner parent re-minted many plan_tick jobs in 24h.",
        severity="warn",
    ),
    _nursery(
        "quest-loop-failing",
        "quest-loop-failing:{ref_id}",
        "A quest's quest_tick loop keeps resting STATUS:failed.",
        severity="warn",
    ),
    _nursery(
        "orphaned-coordinator",
        "orphaned-coordinator:{ref_id}",
        "An active coordinator whose newest loop failed and nothing re-minted.",
        severity="critical",
        triage='get {"path": "todo/get", "id": "<ref_id>"} — close or re-dispatch it.',
    ),
    _nursery(
        "stale-claim",
        "stale-claim:{ref_id}",
        "A claimed-by:* tag older than 3h.",
        severity="warn",
    ),
    _nursery(
        "long-wait",
        "long-wait:{ref_id}",
        "A waiting-for:* tag older than 7d.",
        severity="info",
    ),
    _nursery(
        "stuck-doable",
        "stuck-doable:{ref_id}",
        "A dispatch-candidate leaf idle > 24h.",
        severity="info",
    ),
    _nursery(
        "child-failed-parked",
        "child-failed-parked:{ref_id}",
        "A todo parked on an open child-failed:<job> tag past the budget.",
        severity="warn",
    ),
    _nursery(
        "child-failed-final",
        "child-failed-final:aggregate",
        "Final-failed children, aggregated into one alert.",
        severity="warn",
    ),
    _nursery(
        "stalled-recurring",
        "stalled-recurring:{ref_id}",
        "A recurring todo whose last child is stuck.",
        severity="warn",
    ),
    _nursery(
        "worker-restart",
        "worker-restart:{host}:{process}",
        "A worker process restarted repeatedly in the window (restart storm).",
        severity="critical",
        triage=(
            'get {"path": "job/get", "id": "/logs?host=<host>&process=<process>&level=ERROR&since=2"}'
            " — the crash reason is the first ERROR after a boot."
        ),
    ),
    _nursery(
        "dead-worker",
        "dead-worker:{host}:{process}",
        "A worker process stopped heartbeating.",
        severity="critical",
        triage=(
            "Check the host heartbeat first (host-dark?), then that process's "
            "worker_logs; a daemon that idle-unloads (embedder) is NOT a worker."
        ),
    ),
    _nursery(
        "nas-denied",
        "nas-denied:{host}",
        "A host's workers cannot read the NAS corpus mount (per host, or per "
        "host:process when attributable).",
        severity="critical",
        triage="Remount the corpus share on <host>; see precis-nursery-help.",
    ),
    _nursery(
        "nas-denied",
        "nas-denied:{host}:{process}",
        "One worker process on a host is denied the NAS corpus mount.",
        severity="critical",
        triage="Remount the corpus share on <host>; see precis-nursery-help.",
    ),
    _nursery(
        "host-dark",
        "host-dark:{host}",
        "A fleet host's heartbeat has gone dark.",
        severity="critical",
        triage=(
            "Ping/ssh the host; if it is up, the heartbeat pass or its worker "
            'unit is down — read get {"path": "job/get", "id": "/logs?host=<host>"}.'
        ),
    ),
    _nursery(
        "unattributed-claimant",
        "unattributed-claimant:{host}",
        "A non-fleet identity (container id, no host heartbeat) claimed work.",
        severity="warn",
        triage=(
            "Find who launched a worker under that identity; set "
            "PRECIS_HOST_NAME on legitimate workers, stop the rest."
        ),
    ),
    _nursery(
        "dispatch-stall",
        "dispatch-stall",
        "The single agent-profile executor stopped claiming — planner dark.",
        severity="critical",
        service="minter",
        triage="Is the dispatch pass alive and are executor slots advertised?",
    ),
    _nursery(
        "embed-lane-stalled",
        "embed-lane-stalled",
        "embed_batch jobs are queued but none has completed in the window.",
        severity="critical",
        service="job_inproc",
        triage=(
            "Read watchdog:discovery/embed's detail for the stuck stage; "
            "check the owning worker's embedder logs for admission or probe failures."
        ),
    ),
    _nursery(
        "worker-service-down",
        "worker-service-down:{host}:{service}",
        "A worker-owned local service has been down for ten minutes.",
        severity="critical",
        budget="10 min",
        triage="Check the owning worker's service admission and liveness logs.",
    ),
    _nursery(
        "lane-skipping",
        "lane-skipping:{job_type}",
        "A job_type whose runs are mostly cancelled — down while looking clean.",
        severity="warn",
    ),
    _nursery(
        "unadmitted-load",
        "unadmitted-load:{host}",
        "A host runs load over the threshold with no admitted holder.",
        severity="warn",
        triage="Find what launched it; route it through admit() (gr647996).",
    ),
    _nursery(
        "footprint-drift",
        "footprint-drift:host:{host}",
        "Measured usage outruns the admitted footprint on a host.",
        severity="info",
    ),
    _nursery(
        "footprint-drift",
        "footprint-drift:spread:{job_type}",
        "A job_type's footprint p95/p50 spread misses its size driver.",
        severity="info",
    ),
    _nursery(
        "stale-halt",
        "stale-halt:{ref_id}",
        "A legacy or contextless halted todo awaiting review.",
        severity="info",
        triage=(
            "Read the prior tick's halt summary before resuming the todo; "
            "a triage: comment newer than the halt records the review and "
            "clears the alert."
        ),
        # Held open for a human triage pass by design (gr775646) — the
        # backlog-rot check must not read its age as rot (gr805156).
        hold=True,
    ),
    # ── other producers ────────────────────────────────────────────────
    AlertRule(
        "planner:misconceived",
        "misconceived:{parent_id}",
        "A todo still halted as misconceived after its one plan repair.",
        "info",
        None,
        triage="Review the halt summary; re-scope or retire the todo.",
    ),
    AlertRule(
        "breaker:infra-outage",
        "infra",
        "Repeated infrastructure halts paused the agent todo lane.",
        "critical",
        None,
        triage="Fix the outage; resolving the alert releases audited cohort parks.",
    ),
    AlertRule(
        "nanopub-demote",
        "contradicted-frozen:{hub_ref_id}",
        "A frozen (published) claim hub acquired a live contradicts edge.",
        "warn",
        None,
    ),
    AlertRule(
        "nanopub_mirror",
        "concurrence:{artifact_code}:fi{claim_ref_id}",
        "A mirrored nanopub artifact concurs with a local claim.",
        "info",
        None,
    ),
    AlertRule(
        "nanopub_ots",
        "stuck-pending:{batch_id}",
        "An OpenTimestamps batch has stayed pending past budget.",
        "warn",
        None,
    ),
    AlertRule(
        "nanopub_ots",
        "audit-mismatch",
        "The OTS audit found a published artifact whose proof no longer verifies.",
        "critical",
        None,
        triage="Re-run the OTS audit; a persistent mismatch means a tampered "
        "or re-generated artifact — do not re-stamp until explained.",
    ),
    AlertRule(
        "admit:oversize",
        "{model}:{source}",
        "A prompt exceeded the model's admitted context size at one call site.",
        "warn",
        None,
    ),
    AlertRule(
        "watch:elsevier_truncation",
        "elsevier-truncation:{ref_id}",
        "An Elsevier PDF ingested truncated (publisher-side cut-off).",
        "critical",
        "watch",
        triage="Re-fetch via the OA path; see the alert detail for the ref.",
    ),
    AlertRule(
        "ingest:marker-fallback",
        "marker-fallback",
        "PDF ingest fell back from marker to the plain extractor.",
        "warn",
        "watch",
    ),
    AlertRule(
        "inject_scan",
        "{account}:{folder}:{uidvalidity}:{uid}",
        "A scanned mail message carried a prompt-injection marker.",
        "warn",
        "inject_scan",
    ),
    AlertRule(
        "llm_reconcile:drift",
        "proxy-missing:{model_id}",
        "A catalogued model is missing from the proxy's served list.",
        "warn",
        "llm_reconcile",
    ),
    AlertRule(
        "quota_check:auth",
        "{host}:claude-oauth",
        "The Claude Code subscription OAuth token on a host is expired or unreadable.",
        "critical",
        "quota_check",
        triage="Check CLAUDE_CODE_OAUTH_TOKEN for a Claude Code subscription OAuth token "
        "(sk-ant-oat…). Mint a fresh token with `claude setup-token` on a machine "
        "that is logged in and store it with `precis secret set "
        "CLAUDE_CODE_OAUTH_TOKEN`; do not log in on the worker host. "
        "Agent ticks there are failing until then.",
    ),
    AlertRule(
        "review:empty:{reviewer}",
        "{reviewer}:empty-pass",
        "An LLM reviewer pass produced no output and no tool calls ($0).",
        "warn",
        None,
    ),
    AlertRule(
        "review:tool-starved:{reviewer}",
        "{reviewer}:tool-starved",
        "An LLM reviewer pass wrote prose but never called a precis tool.",
        "warn",
        None,
    ),
    AlertRule(
        "disk_check",
        "{host}:{path}",
        "Free disk on a watched path is under threshold (critical at the hard "
        "line, warn at the soft one).",
        "critical",
        "disk_check",
        triage="`df -h <path>` on <host>; the usual eaters are docker images "
        "and /var/log — see precis-nursery-help.",
        budget="per pass",
    ),
    AlertRule(
        "fetch_oa:openalex_balance",
        "openalex-content-credits-low",
        "The OpenAlex content-credit balance is below the low-water mark.",
        "warn",
        "fetch",
        triage="Read the alert detail: the poll sums the fetch key's daily "
        "budget and prepaid USD balance (key fingerprint in the worker log); "
        "credits bought on another account/key won't show. A "
        "payment/quota-shaped paid-fetch failure also raises it. Top-up is "
        "account billing at "
        "openalex.org/users (Reto); unpaid api.openalex.org legs don't "
        "draw this balance.",
        budget="per fetch pass; the daily pool rolls, prepaid doesn't",
    ),
    AlertRule(
        "orcid_enrich",
        "orcid_enrich:missing_credentials",
        "ORCID enrichment has no API credentials configured.",
        "warn",
        "orcid_enrich",
    ),
    AlertRule(
        "scheduler",
        "unschedulable:{ref_id}",
        "A todo cannot be scheduled by any executor profile.",
        "warn",
        "sweeper",
    ),
    AlertRule(
        "jobstarve",
        "control:{executor}",
        "Control-class jobs sat claimable past the starvation bound "
        "while bulk drains hold the lane.",
        "warn",
        "sweeper",
        triage="Check claim.max_running.derived_drain, the host's "
        "job_inproc claimants, and the derived_drain running count "
        "against the cap.",
        budget="15m",
    ),
    AlertRule(
        "sweeper",
        "off-lane-pin:{host}/{executor}",
        "Jobs pinned to a node that stopped running their executor's pass "
        "were failed as unclaimable.",
        "warn",
        "sweeper",
        triage="Check the node's worker units in its host heartbeat; restore "
        "the compute worker or move the pin (PRECIS_AUTOCATPATH_ROUTE_NODE, "
        "PRECIS_DFT_NODE). Auto-resolves once the pass runs there again.",
        budget="PRECIS_OFF_LANE_PIN_SILENCE_S (4h)",
    ),
    AlertRule(
        "quest_tick",
        "quest:dry-rest/{quest_id}",
        "A quest tick is resting with nothing runnable (dry rest).",
        "warn",
        "quest_loop_reconcile",
    ),
    AlertRule(
        "budget:quota",
        "quota-{window}",
        "An LLM quota window is exhausted — the breaker is open.",
        "critical",
        None,
        triage='get {"path": "llm/get", "id": "/budget"}; nothing LLM-backed runs until the '
        "window rolls or the cap is raised.",
        budget="per window",
    ),
    AlertRule(
        "budget",
        "cap-{window}",
        "An LLM spend cap for a window is hit — the breaker is open.",
        "critical",
        None,
        triage='get {"path": "llm/get", "id": "/budget"}; raise the cap deliberately or wait '
        "for the window.",
        budget="per window",
    ),
    AlertRule(
        "cfp_watch",
        "changed:{ref_id}",
        "A WATCH-tagged call-for-proposal page changed (text or deadline dates).",
        "warn",
        None,
        triage='get {"path": "cfp/get", "id": "<ref>"}; re-read the call at its '
        "meta.source_url, update proposal todos, then resolve the alert.",
    ),
    AlertRule(
        "competency",
        "{kind}:{quest}",
        "A nightly competency question failed: a forbidden handle in the "
        "answer (forbidden), an expected handle found before is gone "
        "(regression), or an expected handle is missing (missing).",
        "warn",
        "competency_check",
        triage="precis mesh competency --quest <quest> lists each question's "
        "status; a missing handle is often just an un-ingested paper, a "
        "regression or forbidden hit is an evidence-graph change to chase.",
        budget="daily check",
    ),
    AlertRule(
        "upstream_watch",
        "moved:{item}",
        "An issue/PR we filed on a GitHub repo we do not own moved since "
        "the last daily check.",
        "warn",
        "upstream_watch",
        triage="The detail names the movement, the suggested response, and "
        "the todo that waits on it; nothing posts upstream without Reto.",
        budget="daily poll",
    ),
    AlertRule(
        "parts_refresh",
        "jlcpcb-api",
        "The daily JLCPCB catalog walk failed — the parts table stays stale.",
        "warn",
        None,
        triage="Read the alert detail (auth/permission vs transport); fallback "
        "is `precis pcb refresh-parts --from-sqlite`.",
    ),
    AlertRule(
        "secret_check",
        "failed:{secret}",
        "The weekly credential check found a configured key its provider "
        "rejects (name, HTTP status and key URL only — never the value).",
        "warn",
        "scheduler",
        triage="Rotate the named credential (`precis secret set`; the key "
        "URL is in the alert detail); `precis secret check` shows live states.",
        budget="weekly cadence",
    ),
    AlertRule(
        "memory_recall",
        "recall-dropped",
        "Weekly P4 memory recall dropped significantly on shared questions "
        "(total or a native/mirror split), or median index + fisheye "
        "tokens at k=5 rose more than 25%.",
        "warn",
        "scheduler",
        triage="Read app_settings['memory_recall:last'] for the misses, then "
        "`precis memory index --set` for the per-query HIT/MISS/STALE table "
        "(--curve for recall versus estimated tokens); fix the regressed "
        "titles/hooks, index path or render cost, then resolve.",
    ),
    AlertRule(
        "quest_traps",
        "score-dropped",
        "The weekly planted-trap quest regression dropped: the frontier "
        "gate leaked a planted untrusted row into the confirmed bands, or "
        "fewer ticks filed an ask (needs/reruns) instead of proposing on "
        "the planted rows than the last recorded run.",
        "warn",
        "scheduler",
        triage="Read app_settings['quest_traps:last'] for the per-run "
        "score and the sandbox quest id, then that quest's logbook for "
        "each tick's reasoning; fix the regressed frontier trust path or "
        "the tick's provisional-row handling, then resolve.",
        budget="weekly cadence",
    ),
    AlertRule(
        "plan_dispatch",
        "plan-moot:{root}",
        "A plan closed itself as moot — its open nodes were set to won't-do.",
        "info",
        "plan_dispatch",
        triage='get {"path": "todo/get", "id": "<root>"}: the alert detail names why the '
        "plan was moot; reopen the root if that call was wrong.",
        # One-shot historical notices, not meant to auto-resolve — the
        # backlog-rot check must not read their age as rot (gr805156).
        hold=True,
    ),
    AlertRule(
        "run_slice:kept:{host}",
        "{folder}",
        "A build or land attempt folder was kept because its work is not "
        "(provably) in the host's hub: a push the hub's secret scan "
        "withheld, a failed push, or a folder the host sweep could not "
        "drop. One alert per folder; it clears when the folder is gone.",
        "warn",
        "run_slice",
        triage="The alert detail names the host and the folder. On that "
        "host read the folder: push its HEAD to the attempt ref once any "
        "withheld secret is out of every commit, or keep what is needed, "
        "then remove the folder; the host's sweep clears the alert within "
        "about a minute of the folder being gone.",
    ),
    AlertRule(
        "run_slice:disk:{host}",
        "{path}",
        "The filesystem holding a host's slice attempt folders is filling: "
        "folders the host sweep keeps (or cannot settle yet) only grow, "
        "and a full volume fails every new slice clone.",
        "warn",
        "run_slice",
        triage="On the named host, look under the named path for kept "
        "attempt folders (each has its own run_slice:kept alert saying "
        "what to do) or free the volume another way; the host sweep "
        "clears this within about a minute of usage falling under the "
        "warn threshold.",
    ),
    AlertRule(
        "repo_lease",
        "stale-holder:{repo}/{job_id}",
        "A job still holds a second repo's land/release lease but its "
        "deadline passed over 15 minutes ago; the lease is ignored.",
        "warn",
        "land_slice",
        triage='get {"path": "job/get", "id": "<job_id>"}: cancel or reap the dead job; '
        "its terminal status clears the lease row for good.",
    ),
    AlertRule(
        "pin_bump",
        "stale-open:{todo}",
        "A pin-bump node is still open over six hours after its release node "
        "tagged, with no live job (a succeeded pin_bump whose land never "
        "appeared counts). Resolves itself once the node closes or the "
        "stale condition clears.",
        "warn",
        "pin_bump",
        triage='get {"path": "todo/get", "id": "<todo>", "view": "comments"}: the pin_bump '
        "job failed, was never dispatched, handed off a land that never "
        "ran, or its gate image wait was cancelled (meta.pin_bump.image "
        "says what it last saw); clear the cause (an ask, a held land, "
        "scripts/build-image precis-dev on the land host) or move the pin "
        "by hand and close the node — a done node resolves this alert "
        "itself on the next dispatcher tick.",
    ),
    AlertRule(
        "lane_health",
        "lane-parked:{lane}",
        "A lane has been parked on a failed health probe for over six hours.",
        "warn",
        "lane_health",
        triage="Re-login or repair the lane's credential on its host "
        "(the alert detail names the parked reason). For claude-sub, check "
        "CLAUDE_CODE_OAUTH_TOKEN for a Claude Code subscription OAuth token "
        "from `claude setup-token`. A green probe "
        "unparks the lane and resolves this — `enabled` stays human.",
    ),
    AlertRule(
        "lane_health",
        "slice-host-fault:{host}",
        "A slice host failed three launches in setup, before any adapter "
        "process, and is out of slice placement for thirty minutes.",
        "warn",
        "lane_health",
        triage="Fix the host-local fault the alert detail names (ops or "
        "clone dir permissions, a full disk, a missing binary); the "
        "hold expires on its own and no todo was charged.",
    ),
    AlertRule(
        "halt_heal",
        "{key}",
        "A cadence halted itself and its supervisor session could not clear "
        "the halt, or the halt came back inside the 24h heal window.",
        "critical",
        None,
        triage="The detail holds the halt note, the supervisor's model "
        "diagnosis and the exact human action; fix the cause, then clear "
        "the halt key (the registry's reset hint). The alert resolves when "
        "the cadence runs a good batch again, never on age.",
        budget="24h heal window; one supervisor session per halt key",
    ),
)

RULES_BY_ID: dict[str, AlertRule] = {r.id: r for r in ALERT_RULES}
assert len(RULES_BY_ID) == len(ALERT_RULES), "duplicate alert rule id"

#: Ids of rules whose open alerts are a by-design hold, not rot
#: (:data:`AlertRule.hold`) — the set ``health_digest``'s
#: ``alert_backlog_rot`` check subtracts from its age-based backlog.
HOLD_RULE_IDS: frozenset[str] = frozenset(r.id for r in ALERT_RULES if r.hold)


def pattern_regex(pattern: str) -> re.Pattern[str]:
    """Compile an id pattern: literal text escaped, every ``{var}`` a
    greedy ``.+`` (a variable may itself contain ``/`` or ``:`` —
    ``llm-degraded:z-ai/glm-4.7-flash/openai_compat/cloud``)."""
    return _pattern_regex(pattern)


@lru_cache(maxsize=512)
def _pattern_regex(pattern: str) -> re.Pattern[str]:
    parts = _VAR_RE.split(pattern)
    return re.compile(".+".join(re.escape(p) for p in parts))


def _literal_len(pattern: str) -> int:
    return len(_VAR_RE.sub("", pattern))


def matches_source(rule: AlertRule, source: str) -> bool:
    return _pattern_regex(rule.rule).fullmatch(source) is not None


def resolve(source: str, fingerprint: str) -> AlertRule | None:
    """The rule a concrete ``(source, fingerprint)`` instance belongs to,
    or ``None`` when unregistered. When several patterns match (``nas-
    denied:{host}`` vs ``nas-denied:{host}:{process}``) the one with the
    most literal text wins — the more specific spelling."""
    best: AlertRule | None = None
    best_len = -1
    for rule in ALERT_RULES:
        if not matches_source(rule, source):
            continue
        subj = rule.subject
        ok = (
            _pattern_regex(subj).fullmatch(fingerprint) is not None
            if subj
            else fingerprint == ""
        )
        if not ok:
            continue
        lit = _literal_len(rule.id)
        if lit > best_len:
            best, best_len = rule, lit
    return best


def rule_id(source: str, fingerprint: str) -> str | None:
    """:func:`resolve` → the registered id string, or ``None``."""
    rule = resolve(source, fingerprint)
    return rule.id if rule is not None else None


def split_id(id_str: str) -> tuple[str, str]:
    """``<source>/<fingerprint>`` → the pair, splitting on the FIRST ``/``
    only (fingerprints may contain ``/``; sources never do)."""
    source, _, fingerprint = id_str.partition("/")
    return source, fingerprint


__all__ = [
    "ALERT_RULES",
    "HOLD_RULE_IDS",
    "RULES_BY_ID",
    "AlertRule",
    "matches_source",
    "pattern_regex",
    "resolve",
    "rule_id",
    "split_id",
]
