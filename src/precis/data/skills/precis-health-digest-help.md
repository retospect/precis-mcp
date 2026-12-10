---
id: precis-health-digest-help
family: work
title: precis — health_digest liveness-net worker pass
summary: hourly outcome-based liveness digest — curated Layer-1 outcome checks + derived cadence-staleness + derived registry coherence, pushed daily/on-degradation as an `alert` + a Discord digest; persistent findings route to auto-closing gripes
answers:
  - what does the hourly health digest actually check?
  - how does a health-digest finding turn into an alert?
  - when does a health-digest result get pushed to me vs stay quiet?
  - what does a pass-dead alert mean (a handler dead inside a live worker)?
  - what does the doctor_tick pass do with the health findings?
applies-to: kind='alert' (alert-source:watchdog:*); kind='gripe' (origin:health-digest-router)
tags: troubleshooting, workflow
kinds: alert, gripe
status: active
---

# precis-health-digest-help — the §D liveness net

`health_digest` is the hourly liveness digest — the slow-rot
sibling of [[precis-nursery-help]] (which pages immediately on an outage).
It catches degradation that unfolds over hours: a discovery pass going
dark, a cadence that stopped firing, a registered pass with zero activity.
A persistent finding routes to a `gripe`; fixing the underlying
condition auto-closes it.

## Findings → alerts

Each non-`ok` check raises an `alert` under
`alert_source="watchdog:<group>"`, severity capped to `info`/`warn` — this
pass never pages. `resolve_stale_alerts` auto-closes whatever goes fresh
again.

Read one open alert in a single call — body, severity/source/state,
fingerprint, seen_count, timestamps, and its links:

```python
get {"path": "alert/get", "id": "<N>", "view": "detail"}
```

Read a routed gripe's report and comments with its `gr…` handle:

```python
get {"path": "gripe/get", "id": "<N>", "view": "full"}
```

## `pass-dead` — a handler dead inside a live worker

The `condition` group (alert source `watchdog:condition`) is a
declarative probe registry, one row per condition with a severity. Its
`pass-dead-on-host` row fires when a handler that logged steadily on a
`(host, process)` over the last 7 days (≥ ~150 rows, so one-off passes
can't false-alarm) has been silent for 4 h while the host still
heartbeats. A slow tier looks back 30 days for handlers with ≥ 40 rows
(a low-traffic host's fetch_oa logs ~15/day, and an outage > 7 days
empties the 7d window) and fires after 12 h of silence. The runner logs
every registered pass every cycle, idle or not, so silence means the
handler is dead or wedged, not merely quiet. Only names that still
resolve to a live pass are watched — a renamed/removed pass's leftover
log history is a ghost, not a death. Deliberate offs are excluded:
disabled services, a `service_config`-gated cadence (`gripe_dispatch`,
`gripe_triage`, `asks_triage`) on a host where it resolves dark (no row,
or prio 0; for `gripe_dispatch` only while another host is lit), and
worker units the host heartbeat reports both inactive and disabled. A scheduler
cadence outcome logged on any host within the silence budget also counts for
a cadence with no host affinity (lease winners change), so a handler that
merely moved hosts is not reported dead. A fresh `scheduler_leases`
claim also counts, but only for model-free cadences (`spends=False`): a
spending cadence claims before the daily-ceiling skip, so its claim proves
nothing and cannot clear an alert. A finding keys as `pass-dead:<host>/<process>/<handler>` at `warn`.
Sibling rows: `pass-wedged` (the
heartbeat stays fresh but the pass's `since` goes stale — it has been
running for hours), `rescue-pass-cadence`, `llm-degraded`,
`dead-generation-claims`, `settings-env-shadowed`.

## Check names — what `get {"path": "alert/get", "id": "/health"}` shows

Each row is one named check; the check `name` is what the health panel,
the `/status` Health sub-tab and (on a finding) the alert's
`meta.rule_id` / fingerprint lead with. Curated Layer-1 outcome checks
plus the bespoke checks that share the `CheckResult` shape:

| check | group | what it watches |
|---|---|---|
| `papers_ingested` | `ingest` | newest paper ref landed within 6h |
| `news` | `ingest` | newest news ref within the live `news_poll` cron gap + slack (≥8h floor) |
| `chunks_extracted` | `ingest` | no live paper newer than the newest chunk, unextracted >6h |
| `chunks_classified` | `discovery` | a ROLE3 classification within 12h while the classify pass is enabled and has eligible chunks |
| `embed` | `discovery` | embed backlog empty, <2h to drain, not growing steadily (idle-aware); stale detail names the first stuck stage — materializer → `embed_batch` → `job_inproc` |
| `chunk_keywords` | `discovery` | fresh (never-keyworded) backlog empty or draining within 6h; a version-stale re-derive burn need only keep moving — months-long ETA by design (gr796455) |
| `morning_brief_cast` | `reading` | the briefing pass ran within 26h |
| `cast_audio` | `reading` | cast_audio narrated a cast within 26h |
| `card_forge` | `reading` | a card_forge job completed within 26h while cards were due |
| `taproot_edges` | `knowledge` | eligible chase findings never sit >6h with no new taproot evidence edge |
| `claim_hub_dedup_index` | `taproot` | no live claim hub missing the `finding_body` embedding claim dedup retrieves over |
| `staged_candidates_fresh` | `nanopub` | staged nanopub candidates still pass the current mint gates |
| `agent_jobs_completing` | `autonomy` | jobs claimed in 6h did not all stall short of `STATUS:succeeded` |
| `lanes_idle_beside_queue` | `autonomy` | no executor has queued work while claiming nothing for an hour |
| `doctor_report_fresh` | `autonomy` | the `doctor_tick` pass wrote a report within twice its fresh window |

## Check names (continued) — infra, meta and deploy

Same table shape; the checks that watch hosts, tool latency, the alert backlog and migrations:

| check | group | what it watches |
|---|---|---|
| `hosts_alive` | `infra` | every recently-active host's `host_heartbeat` row is <15 min old |
| `tool_latency` | `infra` | every verb/kind with ≥10 calls in the last hour has its `tool_calls` p95 under budget (15 s; slower for put/edit draft, perplexity, web, websearch, semanticscholar, youtube); red needs two calls over, not one cold call; each breaching pair raises its own `watchdog:infra/tool_latency/<verb>/<kind>` alert that auto-resolves when the pair clears — a router tracker files only after the alert holds open 24h (the `infra` self-heal budget), and clearing resets that clock, so an intermittent flap accumulates per-pairing alert history under the fingerprint but may never file; the detail carries a per-serving-endpoint p95 (off `session_id`, not the self-declared `client`), the p95 of other pairs' calls overlapping the slow ones, and the count of other pairs over the same hour — endpoint-local vs everywhere plus concurrent traffic slow vs fast separates the pair's own handler path from shared-resource waits |
| `tool_latency_regressed` | `infra` | no verb/kind's last-hour p95 (n≥10) cleared max(2× week, week+1 s) against a ≥30-call trailing week, with the hour median over max(week p95, 1 s) (info) |
| `endpoint_dark` | `infra` | no MCP client label had a gap of ≥30 min that started in the last 2h, followed an hour with ≥20 calls from ≥3 sessions, and had other ledger calls in its final 30 min |
| `frozen_write` | `infra` | no write was refused (`permission denied for table <t>` in `worker_logs`) in the last 2h; on a copied database the old layout is frozen. One `warn` alert per table and logger (`frozen_write/<table>/<logger>`); fix by routing that writer through core, never by granting |
| `alert_backlog_rot` | `meta` | no `alert-state:open` row is >7d old AND untracked, unacked: bound to a live (non-terminal) gripe (link, or router `watchdog-condition:` marker incl. source-wide `source/backlog`, `quest_tick/all`), acked (`meta.acked_until`), or on a by-design hold rule (`AlertRule.hold`: `plan_dispatch/plan-moot`, `nursery:stale-halt`) does not count — the response loop itself rotting (info) |
| `post_migration_steps` | `deploy` | a migration's out-of-transaction step still pending, named in the finding |

## Derived-group check names

Derived groups name their check after the thing they watch:

- `cadence` — each scheduled cadence overdue past `interval + margin`
  (≥15 min floor); fingerprint `watchdog:cadence/{cadence}`. Its
  never-seeded half flags a registered cadence that has never fired on
  any host — fingerprint `<cadence>/never-seeded`. A cadence whose
  service is dark everywhere (deliberately off) is skipped by both
  halves, the same carve-out `pass-dead-on-host` gives disabled
  services.
- `coherence` — `<service>`: a registered PASS that resolves enabled
  somewhere but logged nothing in its window — 24h for rotation passes,
  `max(24h, 1.5 × cadence interval)` for scheduler-cadence-fired ones —
  intended-on but silent.
- `condition` — the probe registry, each row a named
  condition whose finding keys the alert fingerprint:
  `pass-dead-on-host` → `pass-dead:<host>/<process>/<handler>`;
  `rescue-pass-cadence` → `rescue-gap:<handler>` (a rescue handler has not
  run within budget while a live host has demand); `quest-tick-stalled` →
  `quest-tick-stalled:<quest_id>` (a quest's live quest_tick loop is
  queued or past its `at_time` wake beyond the stall budget with no slice
  run); `pass-wedged`; `llm-degraded`; `agent-ticks-toolless` (agent
  ticks are spending without calling a single precis tool);
  `dead-generation-claims` → `dead-gen-claims:<host>/<process>` (claims
  held by a worker generation that is no longer alive);
  `settings-env-shadowed`; `analysis-stale`; `backup-stale` (no backup
  completion stamped in `app_state` `backup.last_run_at` for 36 h: the
  DB-node nightly was skipped by its free-space guard or failed; no record
  is no finding); `backup-failed` → `backup-failed:<kind>` (a DB-node
  backup leg's last run exited non-zero — full disk, guard skip, failed
  archive/sync — and it has not completed since; the leg stamps `app_state`
  `backup.<kind>.failed_at`/`.error` from its EXIT trap and its next
  success deletes them, closing the alert; gr814304); `limiter-bypassed` (fetcher
  traffic but no limiter consume in 24h: failing open); `limiter-cap-full`
  (`host:` rows at the seeding cap, none idle to evict: new hosts run
  unpaced); `limiter-refusing` → `limiter-refusing:<provider>` (a
  provider's limiter row refused calls past a daily floor and is still
  refusing: a starved bucket, spent daily cap, full `llm-api` slot hold,
  or a live Retry-After park); `deploy-fleet-coverage` →
  `deploy-uncovered:<host>` (a live
  host in no overlay deploy group — deploys silently skip it; a managed
  builder lane's `<host>-<user>` beat is covered through its base host
  when it carries the builder unit's `boot_ids` evidence — gr708881),
  `deploy-behind:<host>` (its `meta.code_sha` ≠ the deployed sha),
  `deploy-ledger:stale` (every covered host serves one sha the ledger lacks), `deploy-ledger:unpublished|invalid` (no published overlay group map
  yet; blind until then); `local-serving-pressure` →
  `local-serving-pressure:<host>` (a serving box's KV usage sustained
  over threshold, retractions, or rising host swap-in; one finding per
  box — a `<host>-coder` second identity folds onto its base `<host>`
  when the base also beats); `llm-tier-regression` →
  `llm-tier-regression:<tier>/<rung>` (a ladder offering's weekly
  gold-set pass rate dropped past a threshold against the last recorded
  run, or a scored offering went dark).

## Where does the doctor read these? — `doctor_tick`

`doctor_tick` is the recurring Layer-3 judgment pass (a `claude_inproc`
job) that reads what the checks above publish — the `watchdog:` alerts,
the `conditions.py` findings, the job queue — classifies each by ratio
(a broken pass vs noisy-but-working vs baseline noise), diagnoses via
culprit-localization walks, and files or annotates gripes. It never
raises an alert itself: names like `deploy-behind:<host>`,
`lanes_idle_beside_queue` and `limiter-refusing:<provider>` reach the doctor through the same
fingerprints this page lists. Its report is a per-UTC-day `draft`
(`meta.author='doctor'`) — `doctor_report_fresh` in the table above is
the check that watches the doctor itself — and `meta.transcript` on the
`doctor_tick` job ref holds the pass's own transcript.

## See also

- [[precis-nursery-help]] — the `critical`, page-now sibling reviewer.
- [[precis-alert-help]] — the `alert` kind (lifecycle, dedup, tab).
- [[precis-job-types-help]] — the `doctor_tick` row in the job_type table.
