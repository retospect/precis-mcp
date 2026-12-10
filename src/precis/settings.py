"""DB-resident settings — the non-secret sibling of :mod:`precis.secrets`.

Why (`gr690347`): non-secret config reaches
code as env vars, and env has to survive a chain of launchers before code
sees it — ansible template → launchd plist / systemd unit → asa's stdio MCP
``env`` block → spawned ``precis serve`` → sometimes a ``claude -p`` child.
Every link is a place a value dies silently: a kind gated on ``requires_env``
then just doesn't register, with no error anywhere. Two live incidents
(2026-08) trace to exactly this — asa lost the paper kind, and an API caller
broke for want of its polite-pool email. Fixing ansible repairs one link in
one chain, once; the class recurs with every new spawn path. The DB
connection is the one dependency that provably survives every chain: a
process that can't reach the store crashes at boot by design
(``build_runtime`` retry-then-raise), so anything resolved through the store
is either available uniformly fleet-wide or the process isn't up at all.

**Precedence: DB row → registry env var → compiled default — DB wins.**
This is deliberately the *opposite* of :mod:`precis.secrets` (env-override-
wins there, so a call site can adopt the vault with zero behaviour change
while the value still lives in env). Settings inverts it on purpose: one DB
write repairs every host at once, while a stale env var on a drifted host
would otherwise keep silently winning over the fleet-wide fix. Env stays the
bootstrap/test escape hatch and the ansible baseline becomes the fallback
tier, not the authority.

This module is the promotion of ``precis.budget.settings`` (private to the
budget caps since migration 0067/0070) into a first-class, registered
config layer — a **key registry** (:data:`REGISTRY`, one :class:`SettingSpec`
per known key: name, type, env var, compiled default, one-line doc) plus
typed getters over the same generic ``app_settings`` KV table. A read of a
key *not* in the registry warns once (kills the key-typo-silently-defaults
failure mode) and degrades to ``env(name) → the call's default`` — no DB
tier, because the DB tier needs the env-var name and compiled default the
registry declares; an unregistered key has neither.

Audited mutations lock per key before reading the predecessor or revert
target. The transaction lock covers absent overrides too, so concurrent
writers cannot claim the same predecessor.

A ~60s TTL cache mirrors :mod:`precis.secrets`' ``_CACHE_TTL_SECONDS``
pattern (misses never cached, so a freshly-``set`` value appears
immediately; a hit is reused for the TTL so hot paths don't hit the DB per
read) — a flag flip propagates fleet-wide within a minute without restarts.

**Boundary — what never moves here.** Bootstrap config stays env forever:
``PRECIS_DATABASE_URL``, ``db_connect_retry_seconds``, boot log level —
anything needed before or without the DB, or governing DB-outage behaviour.
Per-host topology facts (``PRECIS_ROOT``, ``corpus_dir``, ``python_roots``,
``embedder_url``, runner designations) stay in the ansible inventory —
declarative, versioned, per-host by construction; this table's ``scope``
column (migration 0067) is reserved for host-scoped rows but resolution
semantics for it are **not implemented** here. Test knobs
(``embedder="mock"``, …) stay env too — tests must not need a DB row.

**Mixed-version fleet discipline**, same rule as the SQL migrations this
sits next to: every read has a sane compiled default (an old process reading
a key a newer process wrote still degrades cleanly), and a semantic change
to what a key *means* mints a **new** key — never repurpose one. Forward-
only.

``precis.budget.settings`` remains the generic, unregistered ``app_settings``
KV surface (arbitrary keys — live_config chain overrides, dream_throttle
intervals, health_digest timestamps, …) that don't fit a static registry
entry; only the four budget-cap keys that motivated ``app_settings`` in the
first place are promoted into :data:`REGISTRY` here. See the module's own
docstring for that boundary.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from psycopg import Connection
from psycopg.pq import TransactionStatus

if TYPE_CHECKING:
    from precis.store import Store

log = logging.getLogger(__name__)

SettingType = Literal["str", "float", "int", "bool"]


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """One declared key in :data:`REGISTRY` — the ``PrecisConfig``
    field-docstring discipline, relocated here so a typo'd key name warns
    instead of silently resolving to a default."""

    key: str
    type: SettingType
    env_var: str | None
    default: object
    doc: str
    #: Agents may flip this key via ``put(kind='job', id='/settings')``
    #: after the user's in-session confirmation (bool keys only).
    agent_settable: bool = False
    #: Writes to this key are method rulings (gr593140): the write path
    #: must record ``reason`` + ``motivating_ref`` naming the ruling —
    #: the CLI refuses a ruling-gated write without them and the web
    #: editor refuses the key outright.
    ruling_gated: bool = False


#: Known settings. Seeded from the four keys ``precis.budget.settings``
#: already resolved DB → env → compiled-default for the budget caps
#: (env var names / defaults pulled from ``precis.budget.meter`` and
#: ``precis.budget.quota`` so behaviour is unchanged).
REGISTRY: dict[str, SettingSpec] = {
    spec.key: spec
    for spec in (
        SettingSpec(
            key="llm.pool_stale_after_s",
            type="int",
            env_var=None,
            default=7200,
            doc="Age in seconds after which a pool usage report is stale.",
        ),
        SettingSpec(
            key="llm.local_first.enabled",
            type="bool",
            env_var="PRECIS_LOCAL_FIRST",
            default=False,
            doc="Master switch for local-first LLM attempts; off preserves callers.",
        ),
        SettingSpec(
            key="inbound_chase.enabled",
            type="bool",
            env_var="PRECIS_INBOUND_CHASE_ENABLED",
            default=False,
            doc="Inbound citer chase on first paper read (td489406); DB row "
            "beats the env bootstrap default, read live without a restart.",
            agent_settable=True,
        ),
        SettingSpec(
            key="llm.decide.mode",
            type="str",
            env_var="PRECIS_LLM_DECIDE",
            default="legacy",
            doc="Default decide() mode for every task-kind prefix: legacy, shadow "
            "or on; llm.decide.<prefix> rows override it.",
        ),
        SettingSpec(
            key="mcp.slice_scope",
            type="str",
            env_var=None,
            default="observe",
            doc="Slice-grant write scope (td575705 G1): off | observe | "
            "enforce. DB-only — a security control never settable by the "
            "sessions it gates; unknown values observe. See "
            "precis.principal and docs/runbooks/dark-factory-arming.md.",
        ),
        *(
            SettingSpec(
                key=f"llm.local_first.set.{name}.mode",
                type="str",
                env_var=f"PRECIS_LOCAL_FIRST_SET_{name.upper()}",
                default="off",
                doc="Named job-set mode: off|shadow|on; requires the master switch.",
            )
            for name in ("triage", "tables", "claims")
        ),
        *(
            SettingSpec(
                key=f"llm.local_first.{name}.escalate_usd_day",
                type="float",
                env_var=f"PRECIS_LOCAL_FIRST_{name.upper()}_ESCALATE_USD_DAY",
                default=budget,
                doc="UTC-day cap on recorded escalated cost_usd for this op.",
            )
            for name, budget in (
                ("triage", 3.0),
                ("table_recipe", 10.0),
                ("dtree", 10.0),
            )
        ),
        SettingSpec(
            key="budget.hourly_usd",
            type="float",
            env_var="PRECIS_BUDGET_HOURLY_USD",
            default=5.0,
            doc="Hourly USD spend cap for the budget circuit breaker "
            "(precis.budget.meter).",
        ),
        SettingSpec(
            key="budget.daily_usd",
            type="float",
            env_var="PRECIS_BUDGET_DAILY_USD",
            default=20.0,
            doc="24h USD spend cap for the budget circuit breaker "
            "(precis.budget.meter).",
        ),
        SettingSpec(
            key="budget.quota_ceiling_pct",
            type="float",
            env_var="PRECIS_QUOTA_CEILING_PCT",
            default=100.0,
            doc="used_percentage ceiling that pauses the claude-OAuth lane "
            "(precis.budget.quota); 100 = pause only on an explicit rejection.",
        ),
        SettingSpec(
            key="llm.quota_fallback_daily_usd",
            type="float",
            env_var="PRECIS_LLM_QUOTA_FALLBACK_DAILY_USD",
            default=5.0,
            doc="UTC-day USD cap, per op, on the quota fallback's paid rungs "
            "(router._quota_fallback_capped): a quota-paused op falls back "
            "to a non-subscription rung only while its recorded fallback "
            "spend today is under this cap; at/over it the op stays "
            "quota-paused. 0 disables the fallback outright.",
        ),
        SettingSpec(
            key="llm.quota_fallback_unpriced_usd",
            type="float",
            env_var="PRECIS_QUOTA_FALLBACK_UNPRICED_USD",
            default=0.25,
            doc="Conservative per-call estimate charged to the quota-fallback "
            "UTC-day cap for a served fallback row whose cost_usd is NULL — "
            "an unmetered call must not bypass the cap.",
        ),
        SettingSpec(
            key="budget.resume_until",
            type="str",
            env_var=None,
            default=None,
            doc="Manual 'resume paid work now' override instant (ISO-8601 "
            "UTC), set from the /budget page. DB-only — no env fallback "
            "makes sense for a one-shot manual override.",
        ),
        SettingSpec(
            key="pcb.easyeda_browser_headers",
            type="bool",
            env_var="PRECIS_EASYEDA_BROWSER_HEADERS",
            default=False,
            doc="Send a spoofed Chrome User-Agent plus Referer on EasyEDA "
            "footprint fetches (precis.pcb.easyeda). Off (default) sends the "
            "honest precis User-Agent. On restores the 2026-08 CloudFront "
            "workaround; EasyEDA may 403 the honest request.",
        ),
        SettingSpec(
            key="chem.cir_enabled",
            type="bool",
            env_var="PRECIS_CHEM_CIR_ENABLED",
            default=True,
            doc="Query NCI/CADD CIR as the chem resolver's fallback and "
            "PubChem corroboration tier (precis.handlers._chem_resolve). "
            "Off skips the leg: PubChem answers come back marked "
            "'uncorroborated: CIR unavailable'. Built for the 2026-10 "
            "CIR TLS outage (gr489605).",
        ),
        SettingSpec(
            key="chem.opsin_enabled",
            type="bool",
            env_var="PRECIS_CHEM_OPSIN_ENABLED",
            default=True,
            doc="Query OPSIN (EBI) as the chem resolver's systematic-name "
            "tier (precis.handlers._chem_resolve). Off skips the leg: "
            "systematic names then resolve via PubChem/CIR only. Built "
            "for OPSIN's TLS stalls in the 2026-10 outage window "
            "(gr489605).",
        ),
        SettingSpec(
            key="si.attention_enabled",
            type="bool",
            env_var="PRECIS_SI_ATTENTION",
            default=True,
            doc="Queue one supplementary-information check when a DOI paper "
            "is opened (web / MCP get / walker touch); off = only explicit "
            "fetch-si queues SI (precis.store.si_links).",
        ),
        SettingSpec(
            key="contact.crossref_mailto",
            type="str",
            env_var="PRECIS_CROSSREF_MAILTO",
            default=None,
            doc="Crossref/habanero polite-pool mailto; unset means the "
            "anonymous pool (94s vs 13s reference walks).",
        ),
        SettingSpec(
            key="contact.polite_email",
            type="str",
            env_var="PRECIS_UNPAYWALL_EMAIL",
            default=None,
            doc="General polite-pool contact email (Unpaywall, OpenAlex, "
            "download User-Agent).",
        ),
        SettingSpec(
            key="schema.auto_migrate",
            type="bool",
            env_var="PRECIS_AUTO_MIGRATE",
            default=False,
            doc="Apply pending DB migrations at daemon startup instead of "
            "refusing to boot (precis.store.migrate.check_schema_at_startup). "
            "Read before the settings store is bound, so the DB tier never "
            "applies — effectively env/default. Docker's entrypoint defaults "
            "it on; the cluster leaves it off (deploys run `precis migrate` "
            "explicitly before daemons start).",
        ),
        SettingSpec(
            key="schema.gate",
            type="str",
            env_var="PRECIS_SCHEMA_GATE",
            default="refuse",
            doc="Startup schema gate mode: 'refuse' exits non-zero on pending "
            "migrations (default), 'warn' logs one loud line and boots anyway "
            "(read-mostly clients of a DB another host migrates — e.g. the "
            "session MCP), 'off' skips the check like "
            "PRECIS_SKIP_SCHEMA_CHECK. Read before the settings store is "
            "bound, so the DB tier never applies — effectively env/default. "
            "PRECIS_AUTO_MIGRATE still wins over 'warn'.",
        ),
        SettingSpec(
            key="dream_consolidate.dry_run",
            type="bool",
            env_var="PRECIS_DREAM_CONSOLIDATE_DRY_RUN",
            default=True,
            doc="Report-only mode for the daily dream_consolidate sweep "
            "(precis.workers.dream_consolidate): the pass plans and logs "
            "what it would retire, writing nothing. Default on — the "
            "service_config gate lights the pass into dry-run, and an "
            "explicit 'off' arms the retirements.",
        ),
        SettingSpec(
            key="pathway.kinetics_mint_enabled",
            type="bool",
            env_var="PRECIS_PATHWAY_KINETICS_MINT_ENABLED",
            default=False,
            doc="Auto-mint an autocatpath_kinetics job (kinetics re-solve + "
            "TPD + (T, p_total) sweep) after each verify- or neb-tier "
            "autocatpath_aggregate (precis_pathway.aggregate_job, "
            "kinetics-engine-v2.md D9); screening never mints. The job "
            "runs as a detached child (submit/poll), so it holds no "
            "ssh_node worker thread and no gpu slot and may run on the "
            "seed hosts; wall budget PRECIS_AUTOCATPATH_KINETICS_SECONDS. "
            "The idem_key carries engine version + environment "
            "fingerprint, so an unchanged re-aggregate mints nothing. "
            "Default off. Explicit autocatpath_kinetics jobs "
            '(create {"path": "pathway/put", "mode": "recompute_kinetics"}) are '
            "unaffected.",
        ),
        SettingSpec(
            key="release.prod_head",
            type="str",
            env_var=None,
            default=None,
            doc="The deployed prod head as JSON {head, deployed_at, landed}, "
            "written by scripts/release after a deploy (the server has no "
            "git); read by precis.plans.gates for sha-in-prod / tests-green. "
            "DB-only — no env fallback.",
        ),
        SettingSpec(
            key="release.unbounced_workers",
            type="str",
            env_var=None,
            default=None,
            doc="Worker shas still running because every deploy since "
            "their start bounced no worker (bounce_scope none/web), as a "
            "JSON list newest first; written by release_deploy, reset by "
            "a full or unrecorded scope; release_confirm accepts them. "
            "DB-only — no env fallback.",
        ),
        SettingSpec(
            key="release.ci_verdicts",
            type="str",
            env_var=None,
            default=None,
            doc="CI verdicts for release candidates as a JSON list of "
            "{sha, range, verdict (green|red), run_id, at}, newest per sha, "
            "capped; written by scripts/release when its gate step learns a "
            "verdict, before any deploy; read first by precis.plans.gates "
            "for tests-green (prod head is the fallback). DB-only — no env "
            "fallback.",
        ),
        SettingSpec(
            key="ci_watch.seen",
            type="str",
            env_var=None,
            default=None,
            doc="ci_watch's processed-run ledger as JSON "
            "{run_id: {at, verdict (green|red|skipped|no-soak), "
            "wf (nightly|soak|scan)}}, "
            "capped at 50 — a run in it is never re-judged, so a "
            "re-tick converges (precis.workers.job_types.ci_watch). "
            "DB-only — no env fallback.",
        ),
        SettingSpec(
            key="release.soak_red",
            type="str",
            env_var=None,
            default=None,
            doc="The newest red soak verdict as JSON {sha, run_id, jobs, "
            "at}: written by scripts/release when a `soak*` check.yml leg "
            "completes non-OK and by scripts/round's debt read, which "
            "re-reads the soak verdict on the last gated main sha at "
            "`cut`/`open`, caches a red read here and refuses while the "
            "row names that sha unresolved. `round soak-clear <sha> "
            "--reason <why>` amends it with a waiver {waived_by (the "
            "peer label), waived_at, reason} for that one sha — a red "
            "on a different sha is not waived; a later all-soak-green "
            "read clears the row including a waiver. "
            "DB-only — no env fallback.",
        ),
        SettingSpec(
            key="release.round",
            type="str",
            env_var=None,
            default=None,
            doc="The shared release-round record as JSON {n, branch, base, "
            "state, owner, cut_at, deploy?}, written by scripts/round when "
            "a verb's round.json write settles and by the factory's release "
            "ops; read by scripts/round status and the release loop. "
            "DB-only — no env fallback.",
        ),
        SettingSpec(
            key="release.repo",
            type="str",
            env_var="PRECIS_RELEASE_REPO",
            default=None,
            doc="GitHub owner/repo whose check.yml runs ci_verdict_poll reads "
            "for a release cut (precis.workers.job_types.ci_verdict_poll). "
            "Unset: the cut's recorded repo, else the checkout's origin remote.",
        ),
        SettingSpec(
            key="release.health_url",
            type="str",
            env_var="PRECIS_RELEASE_HEALTH_URL",
            default=None,
            doc="The full URL of the live web's /healthz that "
            "release_confirm reads for the X-Precis-Boot-Sha header "
            "(precis.workers.job_types.release_confirm) — an operator "
            "setting, no address belongs in the repo. Empty: the web is "
            "not attested and the confirm still passes on the workers. "
            "The fetch is a plain bounded GET — operator-set, so the "
            "SSRF guard does not gate it (gr607271); a failing or "
            "different-sha URL files the confirm's ask.",
        ),
        SettingSpec(
            key="release.no_release_windows",
            type="str",
            env_var="PRECIS_RELEASE_NO_RELEASE_WINDOWS",
            default="00:30-04:30",
            doc="Comma-separated UTC HH:MM-HH:MM windows inside which "
            "release_poll never mints a release-pass "
            "(precis.workers.job_types.release_poll). Each pair is "
            "half-open [start, end); a start later than the end crosses "
            "midnight. The default restates the nightly backup window "
            "(deploy/roles/backups/defaults/main.yml: "
            "backup_window_start_utc / backup_window_end_utc); the "
            "21:30-23:30Z directory-backup window is deliberately NOT in "
            "the default — adding it is a settings change, not code. An "
            "unparsable value blocks the pass (fail-safe). A test pins the "
            "default to the backups role pair so the two cannot drift.",
        ),
        SettingSpec(
            key="release.stage_deadlines",
            type="str",
            env_var=None,
            default='{"cut":30,"gating":180,"fixing":240,"deploying":60,"confirm":45}',
            doc="Minutes per release stage before release_poll's stuck "
            "watchdog files one ask-user ruling todo (td574370). A JSON "
            "object keyed by stage: 'cut' (no CI verdict or run yet), "
            "'gating' (a check.yml run still in flight), 'fixing' (a "
            "recorded red verdict), 'deploying' (the rollout journal is "
            "live), 'confirm' (deployed, runtime unconfirmed). A stage "
            "absent, non-integer or <= 0 is not watched; an unparsable "
            "or non-object value watches nothing (fail closed — no "
            "ask). The approval stage has no key: an open approval ask "
            "is already a human's item. DB-only — no env fallback.",
        ),
        SettingSpec(
            key="release.auto_deploy",
            type="bool",
            env_var=None,
            default=False,
            doc="Standing approval for the factory release loop (td573809, "
            "ruling me573231): when on, the plan tick answers the "
            "release-pass approval 'deploy r<N>' itself once CI is "
            "recorded green on the cut's exact sha and release.round "
            "names an open round on that head sha — whatever the range, "
            "migrations and harness paths included. While on, the ask "
            "mints without the ask-user tag; a definitive refusal (the "
            "setting flipped off, the round record naming another "
            "release, a non-open state or another head) re-tags it "
            "(gr595272). Default off; the "
            "owner turns it on (scripts/prod-precis settings set "
            "release.auto_deploy true). DB-only — no env fallback, so a "
            "drifted host cannot arm it. Rollback and superseding a partial "
            "rollout still ask a human.",
        ),
        SettingSpec(
            key="release.cut_host",
            type="str",
            env_var=None,
            default=None,
            doc="The node (PRECIS_NODE) the first release_cut of a pass "
            "is pinned to (gr713351): the cut's checkout is also the "
            "deploy's, and only a host holding the private deploy "
            "overlay (deploy/inventory + .vault-pass) can deploy from "
            "it. Later cut-pinned jobs follow meta.release.host; this "
            "names where the first cut runs, before that exists. Unset: "
            "plan_dispatch holds the cut with a note (fail closed) "
            "rather than let any ssh_node host claim it. A params."
            "target_node on the node still wins. DB-only — no env "
            "fallback, so a drifted host cannot redirect the cut.",
        ),
        SettingSpec(
            key="pr.factory_builders",
            type="str",
            env_var=None,
            default=None,
            doc="Comma-separated GitHub logins whose pull requests with a "
            "(td<id>) title are factory slices (precis.plans.pr_class). "
            "Unset: devin-ai-integration[bot].",
        ),
        SettingSpec(
            key="gripe.unpark_interval_hours",
            type="float",
            env_var="PRECIS_GRIPE_UNPARK_INTERVAL_HOURS",
            default=48.0,
            doc="Hours between gripe_parked wake-check passes "
            "(precis.workers.gripe_parked): how often each parked gripe's "
            "meta.until condition is re-evaluated. Read live at claim time.",
        ),
        SettingSpec(
            key="gripe_validate.uv_digest_tagged",
            type="str",
            env_var=None,
            default=None,
            doc="Set once gripe_validate has tagged the user-verify asks "
            "minted before the user-verify-digest tag (gr8887632); from then "
            "on the ask is read by that tag alone. DB-only, written by "
            "precis.cli.gripe.uv_digest_asks.",
        ),
        SettingSpec(
            key="contact.edgar_user_agent",
            type="str",
            env_var="PRECIS_EDGAR_USER_AGENT",
            default="precis-mcp (+https://github.com/retospect/precis-mcp)",
            doc="SEC EDGAR requires a User-Agent with contact info.",
        ),
        SettingSpec(
            key="idea_feed.daily_usd",
            type="float",
            env_var="PRECIS_IDEA_FEED_DAILY_USD",
            default=1.0,
            doc="UTC-day USD cap on the idea_feed novelty judge's routed "
            "calls (precis.workers.idea_feed): spend is summed from "
            "llm_call_log rows with source='idea_feed' — the per-op cap "
            "shape of llm.quota_fallback_daily_usd. At/over the cap the "
            "pass skips the judge (hits still land next fire); "
            "unreadable accounting fails closed. 0 disables the judge "
            "outright.",
        ),
        SettingSpec(
            key="idea_feed.arxiv_categories",
            type="str",
            env_var="PRECIS_IDEA_FEED_ARXIV_CATEGORIES",
            default="cs.AI,cs.CL,cs.IR,cs.LG,cond-mat.mes-hall,physics.chem-ph",
            doc="Comma-separated arXiv listing-RSS categories the daily "
            "idea_feed poll fetches (rss.arxiv.org/rss/<cat>) — the set "
            "matching the roadmap pillars (gr543714 spec). One feed GET "
            "per category per lit fire through the shared arxiv limiter.",
        ),
        SettingSpec(
            key="upstream_watch.author",
            type="str",
            env_var="PRECIS_UPSTREAM_AUTHOR",
            default="retospect",
            doc="GitHub login whose authored issues/PRs on repos it does "
            "not own the upstream_watch worker polls daily "
            "(precis.workers.upstream_watch). The search's -user:<login> "
            "clause is the own-repo exclusion.",
        ),
        SettingSpec(
            key="contact.wikipedia_ua",
            type="str",
            env_var="PRECIS_WIKIPEDIA_UA",
            default="precis-mcp/2.0 (+https://github.com/retospect/precis-mcp)",
            doc="Wikimedia requires a descriptive User-Agent with contact "
            "info; generic/empty UAs get hard-blocked.",
        ),
        SettingSpec(
            key="factory.free_lane_wait_min",
            type="int",
            env_var="PRECIS_FACTORY_FREE_LANE_WAIT_MIN",
            default=20,
            doc="Minutes a run_slice submit parks while every fit "
            "flat-rate (free or subscription) builder lane is at its cap "
            "before a metered lane may take the pick (gr573563; free and "
            "subscription share the pick's tier 0 since gr685753, "
            "measured in wait_parks * LANE_FULL_BACKOFF). 0 pays "
            "immediately, a negative value reads as 0.",
        ),
        SettingSpec(
            key="factory.explore.share",
            type="float",
            env_var="PRECIS_FACTORY_EXPLORE_SHARE",
            default=0.2,
            doc="Share of code builds on a multi-model lane that run the "
            "lane's least-observed model instead of its default (gr761723).",
        ),
        SettingSpec(
            key="factory.overlap_hold_max_runs",
            type="int",
            env_var="PRECIS_FACTORY_OVERLAP_HOLD_MAX_RUNS",
            default=3,
            doc="Ended run_slice runs after which a build that has not "
            "landed stops holding the file-overlap lock (td603849) while "
            "it rebuilds or waits for its pre-land review; it still holds "
            "while its land_slice is live. Builds that did not converge "
            "with their reviewers held 30 queued builds for up to 23 h "
            "(2026-11-19). 0 never lifts the hold, a negative value reads "
            "as 0.",
        ),
        SettingSpec(
            key="factory.deny_relaxed",
            type="bool",
            env_var=None,
            default=False,
            doc="DB-only. When true, the factory deny-write set shrinks to "
            "lanes.HUMAN_ONLY_PATHS + lanes.INTERIM_DENY (td574937 E1; "
            "Reto: 'I am happy taking the risk, we have backups'); engine "
            "paths get a review and a checked land instead of a deny "
            "rule. Off, absent or unreadable keeps the full "
            "FACTORY_DENY_WRITE_PATHS plus HUMAN_ONLY_PATHS — nothing "
            "turns on by default; the coordinator flips it after E1 is "
            "deployed.",
        ),
        SettingSpec(
            key="factory.open_repos",
            type="str",
            env_var=None,
            default=None,
            doc="DB-only. Comma-separated repos besides precis the factory "
            "may build slices in (lanes.open_repos, td659522). A name "
            "counts only when lanes.known_repos() has a build profile "
            "with a lander for it. Unset, absent or unreadable: a todo tagged repo:<other> "
            "is skipped by plan_dispatch and refused by run_slice.",
        ),
        SettingSpec(
            key="factory.gripe_trust",
            type="str",
            env_var=None,
            default="all",
            doc="DB-only. Filer-trust rule of the gripe_dispatch intake "
            "(precis.workers.gripe_dispatch). 'all' (default; Reto "
            "2026-11-10: legacy gripes are all trusted for now) skips the "
            "filer check; 'filer' keeps the earlier rule — only a Claude "
            "Code client, a human account, or a ci_watch ci.sig gripe is "
            "dispatched. Hold tags, a live linked todo, the age floor "
            "and lane capacity apply either way. An unrecognised value "
            "reads as 'filer'.",
        ),
        SettingSpec(
            key="factory.gripe_dispatch.queue_depth",
            type="int",
            env_var=None,
            default=2,
            doc="DB-only. Target queued, unclaimed build jobs per free executor "
            "slot on live code-capable hosts. Bounds how far ahead gripe text "
            "is frozen into chains; host claim loops alone admit running work.",
        ),
        SettingSpec(
            key="factory.gripe_dispatch.max_parked",
            type="int",
            env_var=None,
            default=500,
            doc="DB-only. Last-resort backstop on gripe fix chains whose "
            "build is not live (no running job or claim: queued, "
            "file-overlap held, paused, blocked, ask-user, waiting-for:*, "
            "child-failed:*) in the gripe_dispatch intake "
            "(precis.workers.gripe_dispatch); the queued queue_depth "
            "buffer counts here. Such work holds no running slot and is never closed by a timer, so the count of "
            "parked chains is no longer a brake; at this many the pass "
            "still mints nothing and logs why. The brake is the cause-based "
            "breaker (factory.gripe_dispatch.breaker_parks).",
        ),
        SettingSpec(
            key="factory.gripe_dispatch.breaker_parks",
            type="int",
            env_var=None,
            default=5,
            doc="DB-only. K of the cause-based breaker "
            "(precis.plans.lane_breaker): when the newest K ended "
            "run_slice builds on one lane or one host all failed of the "
            "same engine cause (lane auth, HTTP 401/403, quota/rate/"
            "transport, failure_class=infra, host refusal) across at "
            "least two build nodes, one ask-user todo names it and new "
            "builds stop going there until the ask is closed. Every other "
            "lane and host keeps dispatching.",
        ),
        SettingSpec(
            key="factory.gripe_dispatch.moot_cooldown_hours",
            type="int",
            env_var=None,
            default=6,
            doc="DB-only. Hours a gripe stays out of gripe_dispatch "
            "candidates after its plan dropped on a moot verdict the "
            "tick could not resolve (meta.dispatch_cooldown_until, "
            "gr759153): an unproven 'already fixed' claim pauses the "
            "re-mint loop instead of feeding it. 0 disables the "
            "cooldown.",
        ),
        SettingSpec(
            key="factory.gripe_dispatch.stall_hours",
            type="int",
            env_var=None,
            default=6,
            doc="DB-only. Hours a gripe fix chain's whole plan may sit "
            "untouched (build not live, nothing live in the plan, no open "
            "ask-user todo in it) before the gripe_dispatch pass opens ONE "
            "ask-user todo on the chain: resume, start over, or drop. The "
            "chain is never closed by the sweep; the open ask keeps it "
            "parked and out of the sweep. The gripe counts the asks "
            "(chain-stalls:<n>).",
        ),
        SettingSpec(
            key="factory.todo_dispatch.enabled",
            type="bool",
            env_var=None,
            default=False,
            doc="DB-only. Switch of the todo dispatch pass "
            "(precis.workers.todo_dispatch), which runs right after the "
            "gripe_dispatch pass on a host where that service is lit and "
            "mints one todo-build chain for each open todo tagged "
            "factory:build that passes its checks. Off (default): the "
            "pass reads nothing and writes nothing.",
        ),
        SettingSpec(
            key="factory.todo_dispatch.max_open",
            type="int",
            env_var=None,
            default=3,
            doc="DB-only. Todo chains the todo dispatch pass may hold open "
            "at once (every chain whose build has not landed counts, "
            "including one in its brief step or stalled). In a pass where "
            "the gripe dispatcher finds no eligible gripe the pass may "
            "start chains beyond this up to the build slots that pass "
            "left free, at most three new chains per pass. A negative "
            "value reads as 0. Chains already started are never cancelled.",
        ),
        SettingSpec(
            key="asks_triage.tier",
            type="str",
            env_var="PRECIS_ASKS_TRIAGE_TIER",
            default="big",
            doc="LLM tier for the asks_triage pass's per-row triage call "
            "(precis.workers.asks_triage, gr652333): a router tier name "
            "(frontier|big|medium) or a retired alias. Default 'big' — "
            "the spec's recommended Sonnet-class posture; 'frontier' is "
            "the 'clever' upgrade for a stubborn backlog, 'medium' the "
            "cheap downgrade. Unknown values fall back to 'big'.",
        ),
        SettingSpec(
            key="release.red_waiver",
            type="str",
            env_var=None,
            default="on",
            doc="DB-only. The release gate's 'deploy anyway and gripe' "
            "waiver (precis.plans.red_waiver; Reto 2026-11-10). 'on' "
            "(default): a TEST red on a release cut whose 1-2 failing "
            "tests and cut range touch no hard-stop pattern is waived "
            "once — a top-priority broken-build gripe is filed and the "
            "pass proceeds to deploy without a re-cut. 'off': the "
            "release-fix loop runs as before. An unrecognised value "
            "reads as 'off'.",
        ),
        SettingSpec(
            key="release.fix_mode",
            type="str",
            env_var=None,
            default="clusters",
            doc="DB-only. How a TEST red on a release branch is fixed "
            "(ci_red_digest). 'clusters' (default): the digest splits the "
            "failures into clusters, one cheap fixer each. 'owner': every "
            "test-red iteration gets ONE fixer, pinned to the model "
            "ladder's top rung, that owns every failure of the run. "
            "'escalate': iteration 1 splits into clusters, iteration 2 "
            "and later get the one owner fixer. An unrecognised value or "
            "a failed read reads as 'clusters'.",
        ),
        SettingSpec(
            key="release.auto_carry",
            type="bool",
            env_var=None,
            default=True,
            doc="DB-only. The automatic carry (gr741489, "
            "precis.workers.job_types.release_carry). On (default): when "
            "the deploy gate holds an open release on a corrective commit "
            "that landed on main after the cut, the factory cherry-picks "
            "it onto release/r<N> itself — a plain pick proven an exact "
            "copy, pushed as a fast-forward, never after the deploy "
            "started — and the carry ask files only when that cannot be "
            "done (a conflict, a failed proof). Off: the carry ask files "
            "at once, as before. An unrecognised value or a failed read "
            "reads as off.",
        ),
        SettingSpec(
            key="trust.gate.endpoint_tol_ev",
            type="float",
            env_var=None,
            default=None,
            ruling_gated=True,
            doc="DB-only. Ruling-gated override of the barrier trust gate's "
            "endpoint-agreement tolerance (eV), applied when grading fresh "
            "results and used for unstamped records ahead of the engine "
            "constant and the 0.05 eV baked default (gr593140 ruling "
            "2026-11-12: the agent must never "
            "change its own gate; only a human method ruling may). Written "
            "only from the CLI (`precis settings set` with --reason and "
            "--motivating-ref naming the ruling — the CLI refuses a "
            "ruling-gated write without them) — the MCP /settings door "
            "refuses non-agent-settable keys, so the quest agent's tool set "
            "cannot reach it. The value must be finite and non-negative — "
            "NaN/±∞/negative writes are refused (a NaN tolerance would pass "
            "every record), and a stored one reads as no override. Read "
            "live by precis.utils.trust_gate; the "
            "trust view labels recorded tolerances `(stamped)` and a ruling "
            "used as a fallback `(ruling)`.",
        ),
        SettingSpec(
            key="trust.gate.min_independent_seeds",
            type="int",
            env_var=None,
            default=2,
            ruling_gated=True,
            doc="DB-only. Ruling-gated minimum of distinct same-engine seeds "
            "the barrier trust gate requires (gr517804 R6 shipped the "
            "default 2; gr593140 makes the number ruling-only). Values < 2 "
            "read as no override — a sub-2 value is a typo that would vacate "
            "the gate, not a ruling. Same write boundary as "
            "trust.gate.endpoint_tol_ev.",
        ),
        SettingSpec(
            key="trust.gate.absurd_barrier_ev",
            type="float",
            env_var=None,
            default=None,
            ruling_gated=True,
            doc="DB-only. Ruling-gated override of the absurd-magnitude "
            "barrier bound (eV; the compiled default is "
            "precis.quest.frontier._BARRIER_ABSURD_EV). Same write boundary "
            "as trust.gate.endpoint_tol_ev.",
        ),
        SettingSpec(
            key="trust.gate.twin_tol_ev",
            type="float",
            env_var=None,
            default=None,
            ruling_gated=True,
            doc="DB-only. Ruling-gated override of the twin-disagreement "
            "tolerance (eV; the compiled default is "
            "precis.quest.compute._TWIN_BARRIER_TOL_EV). Same write "
            "boundary as trust.gate.endpoint_tol_ev.",
        ),
        SettingSpec(
            key="cluster.gateway_host",
            type="str",
            env_var="PRECIS_GATEWAY_HOST",
            default=None,
            doc="Name of the gateway host: the node running the agent-profile "
            "worker, the web/MCP gateway and the loopback SMALL model server; "
            "the deploy sets it from the inventory variable gateway_host. "
            "Unset: sandbox_run refuses every target, the SMALL drain bands "
            "do not mint and the gateway-pinned cadences run nowhere.",
        ),
    )
}

#: Process-bound store call sites don't thread one through use. ``bind_store``
#: sets it at boot (mirrors ``precis.secrets``); CLI one-shots and tests pass
#: ``store=`` explicitly or rely on env/compiled defaults.
_STORE: Store | None = None

#: Short cache so a hot getter doesn't hit the DB every call, while a write
#: still propagates within one TTL without LISTEN plumbing. Misses are never
#: cached, so a freshly-``set`` value appears immediately.
_CACHE_TTL_SECONDS = 60.0
_cache: dict[str, tuple[float, str]] = {}
_cache_lock = threading.Lock()

#: Warn-once guard so a persistently-typo'd key doesn't spam the log.
_warned: set[str] = set()


def bind_store(store: Store | None) -> None:
    """Bind the process-wide store settings resolve through (or clear it)."""
    global _STORE
    _STORE = store
    invalidate()


def invalidate(key: str | None = None) -> None:
    """Drop cached values — one key, or all. Call after a write."""
    with _cache_lock:
        if key is None:
            _cache.clear()
        else:
            _cache.pop(key, None)


def _warn_once(guard: str, msg: str) -> None:
    if guard not in _warned:
        _warned.add(guard)
        log.warning(msg)


def _db_read_strict(store: Store, key: str) -> str | None:
    """One ``app_settings`` read that propagates failures: ``None`` means
    the row is genuinely unset, anything else raises. For callers whose
    default-on-error policy must differ from default-on-unset (a security
    control that fails closed)."""
    # The pool may lend a caller's open transaction. Roll back a failed
    # query before the best-effort reader catches it and uses its fallback.
    with store.pool.connection() as conn:
        borrowed = (
            isinstance(conn, Connection)
            and conn.info.transaction_status == TransactionStatus.INTRANS
        )
        with conn.transaction() if borrowed else nullcontext():
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = %s", (key,)
            ).fetchone()
    return str(row[0]) if row else None


def _db_read(store: Store, key: str) -> str | None:
    """One ``app_settings`` read. Best-effort: a missing table / unreachable
    DB returns ``None`` (caller falls through to env / default) rather than
    raising, so this module ships dark on an un-migrated DB."""
    try:
        return _db_read_strict(store, key)
    except Exception:
        log.debug(
            "settings: app_settings read failed for %s (table missing?)",
            key,
            exc_info=True,
        )
        return None


def _identity_summary() -> str:
    """Compact ``updated_by`` string for a write — reuses the same client
    identity the vault audit row computes (:func:`precis.secrets.client_identity`,
    migration 0111) rather than duplicating the host/user/pid/argv logic."""
    from precis.secrets import client_identity

    host, user, pid, _ppid, process = client_identity()
    return f"{user}@{host} pid={pid} {process}"


def _resolve_raw(
    key: str, *, store: Store | None, default: object | None
) -> tuple[object | None, str]:
    """Tiered resolution returning the raw (uncoerced) value plus the layer
    it came from. DB values are always ``str`` (the column type); the
    ``"default"`` layer returns ``default`` (or the registry default)
    exactly as given, so a typed getter can coerce either shape."""
    entry = REGISTRY.get(key)
    if entry is None:
        _warn_once(
            f"unregistered:{key}",
            f"settings: read of unregistered key {key!r} — register it in "
            "precis.settings.REGISTRY. Resolving env-only (no DB tier).",
        )
        env_val = os.environ.get(key)
        if env_val:
            return env_val, "env"
        return default, "default"

    st = store if store is not None else _STORE
    if st is not None:
        now = time.monotonic()
        with _cache_lock:
            hit = _cache.get(key)
            if hit is not None and hit[0] > now:
                return hit[1], "db"
        val = _db_read(st, key)
        if val is not None:
            with _cache_lock:
                _cache[key] = (now + _CACHE_TTL_SECONDS, val)
            return val, "db"

    if entry.env_var:
        env_val = os.environ.get(entry.env_var)
        if env_val:
            return env_val, "env"

    eff_default = default if default is not None else entry.default
    return eff_default, "default"


def _coerce_float(raw: object | None, key: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return float(str(raw))
    except ValueError:
        _warn_once(f"badfloat:{key}", f"settings: {key} value {raw!r} is not a float")
        return None


def _coerce_int(raw: object | None, key: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    try:
        return int(str(raw))
    except ValueError:
        _warn_once(f"badint:{key}", f"settings: {key} value {raw!r} is not an int")
        return None


_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off"})


def _coerce_bool(raw: object | None, key: str) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in _TRUE_STRINGS:
        return True
    if s in _FALSE_STRINGS:
        return False
    _warn_once(f"badbool:{key}", f"settings: {key} value {raw!r} is not a bool")
    return None


def get_str(
    key: str, *, store: Store | None = None, default: str | None = None
) -> str | None:
    """Resolve ``key`` as a string. See the module docstring for the order."""
    raw, _layer = _resolve_raw(key, store=store, default=default)
    return None if raw is None else str(raw)


def gateway_host(*, store: Store | None = None) -> str | None:
    """The configured gateway host name (``cluster.gateway_host``), stripped;
    ``None`` when unset or blank."""
    value = (get_str("cluster.gateway_host", store=store) or "").strip()
    return value or None


def get_float(
    key: str, *, store: Store | None = None, default: float | None = None
) -> float | None:
    """Resolve ``key`` as a float, or ``None`` when unset / unparsable."""
    raw, _layer = _resolve_raw(key, store=store, default=default)
    return _coerce_float(raw, key)


def get_int(
    key: str, *, store: Store | None = None, default: int | None = None
) -> int | None:
    """Resolve ``key`` as an int, or ``None`` when unset / unparsable."""
    raw, _layer = _resolve_raw(key, store=store, default=default)
    return _coerce_int(raw, key)


def get_bool(
    key: str, *, store: Store | None = None, default: bool | None = None
) -> bool | None:
    """Resolve ``key`` as a bool (``1/true/yes/on`` / ``0/false/no/off``,
    case-insensitive), or ``None`` when unset / unparsable."""
    raw, _layer = _resolve_raw(key, store=store, default=default)
    return _coerce_bool(raw, key)


def get(
    key: str, *, store: Store | None = None, default: object | None = None
) -> object | None:
    """Resolve ``key`` coerced to its registered type (``str`` for an
    unregistered key). Convenience for a caller that doesn't want to pick a
    specific typed getter."""
    value, _layer = resolve(key, store=store, default=default)
    return value


def resolve(
    key: str, *, store: Store | None = None, default: object | None = None
) -> tuple[object | None, str]:
    """Like :func:`get` but also returns the layer the value resolved from —
    ``"db" | "env" | "default"`` — for the CLI/web/doctor surfaces."""
    entry = REGISTRY.get(key)
    raw, layer = _resolve_raw(key, store=store, default=default)
    kind: SettingType = entry.type if entry else "str"
    if kind == "float":
        return _coerce_float(raw, key), layer
    if kind == "int":
        return _coerce_int(raw, key), layer
    if kind == "bool":
        return _coerce_bool(raw, key), layer
    return (None if raw is None else str(raw)), layer


def register(spec: SettingSpec) -> None:
    """Register a key declared outside this module — plugin packages
    (``precis_bio``, ``precis_chem``) own their enable flags and register
    them at import time, before their kind specs reach the gate. Idempotent
    for an identical re-registration (module re-import); a *conflicting*
    respec raises — two owners disagreeing about a key is a bug, not a race
    to win."""
    existing = REGISTRY.get(spec.key)
    if existing == spec:
        return
    if existing is not None:
        raise ValueError(
            f"settings key {spec.key!r} already registered with a different spec"
        )
    REGISTRY[spec.key] = spec


def is_available(key: str, *, store: Store | None = None) -> bool:
    """True iff ``key`` resolves to a usable value anywhere: non-``None``,
    non-empty, and — for a bool-typed key — actually ``True`` (an enable
    flag resolving ``False`` must gate its kind *off*, not count as set).
    Used by the kind-availability gate (parallel to
    ``KindSpec.requires_env`` / ``precis.secrets.is_available``)."""
    value = get(key, store=store)
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and not value.strip():
        return False
    return True


def advertised_env_presence() -> list[str]:
    """Registered keys whose env var is set in *this process's* environment
    — self-reported into ``host_heartbeat.meta`` (``settings_env_present``)
    so the condition registry can flag a host still carrying a value now
    shadowed by a DB row (db-resident-settings.md slice 4 visibility).
    Presence only, never the value."""
    return sorted(
        key
        for key, spec in REGISTRY.items()
        if spec.env_var and os.environ.get(spec.env_var)
    )


def list_settings(*, store: Store | None = None) -> list[dict[str, object]]:
    """The registered inventory: ``[{key, value, layer, type, doc, env_var,
    updated_at, updated_by}]`` — one row per :data:`REGISTRY` entry, sorted by
    key. ``updated_at``/``updated_by`` are ``None`` unless a DB row exists."""
    out: list[dict[str, object]] = []
    st = store if store is not None else _STORE
    for key in sorted(REGISTRY):
        entry = REGISTRY[key]
        value, layer = resolve(key, store=store)
        updated_at: object | None = None
        updated_by: str | None = None
        if st is not None and layer == "db":
            updated_at, updated_by = _db_meta(st, key)
        out.append(
            {
                "key": key,
                "value": value,
                "layer": layer,
                "type": entry.type,
                "doc": entry.doc,
                "env_var": entry.env_var,
                "updated_at": updated_at,
                "updated_by": updated_by,
            }
        )
    return out


def _db_meta(store: Store, key: str) -> tuple[object | None, str | None]:
    """Best-effort ``(updated_at, updated_by)`` for ``list_settings`` — a
    separate, uncached query since listing wants a live view. Falls back to
    ``updated_at``-only on a DB that hasn't taken 0125 yet."""
    import psycopg

    try:
        with store.pool.connection() as conn:
            try:
                row = conn.execute(
                    "SELECT updated_at, updated_by FROM app_settings WHERE key = %s",
                    (key,),
                ).fetchone()
            except psycopg.errors.UndefinedColumn:
                conn.rollback()
                row = conn.execute(
                    "SELECT updated_at, NULL FROM app_settings WHERE key = %s",
                    (key,),
                ).fetchone()
    except Exception:
        return None, None
    if row is None:
        return None, None
    return row[0], row[1]


# ── write side (CLI + web editor) ─────────────────────────────────────────


class NoSettingHistory(ValueError):
    """There is no previous override to restore."""


def _audit(
    conn: Connection,
    key: str,
    old: str | None,
    new: str | None,
    *,
    actor: str,
    reason: str | None,
    motivating_ref: str | None,
    confirmed_quote: str | None,
) -> None:
    """Write the audit inside the mutation transaction."""
    import psycopg

    try:
        with conn.transaction():
            conn.execute(
                "INSERT INTO app_settings_audit (key, old_value, new_value, "
                "actor, reason, motivating_ref, confirmed_quote) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (key, old, new, actor, reason, motivating_ref, confirmed_quote),
            )
    except psycopg.errors.UndefinedTable:
        # Legacy operator writes keep their rolling-deploy fallback.
        if confirmed_quote is not None or (
            (spec := REGISTRY.get(key)) is not None and spec.agent_settable
        ):
            raise
        log.warning("settings: app_settings_audit missing (pre-audit DB)")


def _upsert(conn: Connection, key: str, value: str, actor: str) -> None:
    import psycopg

    try:
        with conn.transaction():
            conn.execute(
                "INSERT INTO app_settings (key, value, updated_at, updated_by) "
                "VALUES (%s, %s, now(), %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
                "updated_at = now(), updated_by = EXCLUDED.updated_by",
                (key, value, actor),
            )
    except psycopg.errors.UndefinedColumn:
        # Roll back just the savepoint so the per-key lock stays held.
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at) "
            "VALUES (%s, %s, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
            "updated_at = now()",
            (key, value),
        )


def _change_setting(
    key: str,
    value: str | None,
    *,
    store: Store,
    reason: str | None,
    motivating_ref: str | None,
    confirmed_quote: str | None,
    revert: bool = False,
) -> tuple[str | None, str | None]:
    from precis.store.revision_context import current_revision_context

    context = current_revision_context()
    actor = (context.actor if context else None) or _identity_summary()
    with store.pool.connection() as conn:
        # A row lock cannot serialize writes to an absent key. Use a
        # transaction-scoped lock shared by set, clear and revert.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"app_settings:{key}",),
        )
        if revert:
            previous = conn.execute(
                "SELECT old_value FROM app_settings_audit "
                "WHERE key = %s ORDER BY id DESC LIMIT 1",
                (key,),
            ).fetchone()
            if previous is None:
                raise NoSettingHistory(key)
            value = previous[0]
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = %s", (key,)
        ).fetchone()
        old = None if row is None else str(row[0])
        if value is None:
            conn.execute("DELETE FROM app_settings WHERE key = %s", (key,))
        else:
            _upsert(conn, key, value, actor)
        _audit(
            conn,
            key,
            old,
            value,
            actor=actor,
            reason=reason,
            motivating_ref=motivating_ref,
            confirmed_quote=confirmed_quote,
        )
    invalidate(key)
    return old, value


def set_setting(
    key: str,
    value: object,
    *,
    store: Store,
    reason: str | None = None,
    motivating_ref: str | None = None,
    confirmed_quote: str | None = None,
) -> tuple[str | None, str | None]:
    """Upsert an audited DB override, returning its old and new raw values."""
    return _change_setting(
        key,
        str(value),
        store=store,
        reason=reason,
        motivating_ref=motivating_ref,
        confirmed_quote=confirmed_quote,
    )


def clear_setting(
    key: str,
    *,
    store: Store,
    reason: str | None = None,
    motivating_ref: str | None = None,
    confirmed_quote: str | None = None,
) -> None:
    """Delete the override and audit the clear (new value NULL)."""
    _change_setting(
        key,
        None,
        store=store,
        reason=reason,
        motivating_ref=motivating_ref,
        confirmed_quote=confirmed_quote,
    )


def revert_setting(
    key: str,
    *,
    store: Store,
    reason: str,
    motivating_ref: str,
    confirmed_quote: str,
) -> tuple[str | None, str | None]:
    """Restore the latest audit row's old override, or clear it if absent."""
    return _change_setting(
        key,
        None,
        store=store,
        reason=reason,
        motivating_ref=motivating_ref,
        confirmed_quote=confirmed_quote,
        revert=True,
    )


def audit_history(key: str, *, store: Store, limit: int = 10) -> list[dict[str, Any]]:
    """Newest-first ``app_settings_audit`` rows for ``key``."""
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT id, created_at, actor, old_value, new_value, reason, "
            "motivating_ref, confirmed_quote FROM app_settings_audit "
            "WHERE key = %s ORDER BY id DESC LIMIT %s",
            (key, limit),
        ).fetchall()
    names = (
        "id",
        "at",
        "actor",
        "old",
        "new",
        "reason",
        "motivating_ref",
        "confirmed_quote",
    )
    return [dict(zip(names, r, strict=True)) for r in rows]


__all__ = [
    "REGISTRY",
    "SettingSpec",
    "advertised_env_presence",
    "audit_history",
    "bind_store",
    "clear_setting",
    "gateway_host",
    "get",
    "get_bool",
    "get_float",
    "get_int",
    "get_str",
    "invalidate",
    "is_available",
    "list_settings",
    "register",
    "resolve",
    "revert_setting",
    "set_setting",
]
