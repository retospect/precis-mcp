---
id: precis-alert-help
family: work
title: precis — the alert kind (machine-detected ops/health conditions)
summary: the alert kind — background passes raise deduped, auto-resolving alerts for spin loops, stale claims, stalled recurrings; surfaced by the /alerts web tab
answers:
  - is the embedder (or any subsystem) healthy right now?
  - what does an alert mean and who raised it?
  - is a specific failure id open, and has it come back before?
  - how do I triage or resolve an open alert?
  - how do I ack an alert for a few hours without resolving it?
  - why did an alert I resolved come back under a new id?
  - which background passes raise alerts, and for what conditions?
  - does an alert show up in normal search?
applies-to: alert/get, alert/search; precis.alerts.raise_alert / resolve_stale_alerts / resolve_alert; /alerts web tab
status: active
tags: [troubleshooting]
kinds: [alert]
---

# precis-alert-help — the `alert` kind

An **alert** is a machine-detected operational / health condition —
a worker spin loop, a dark host, a stalled recurring, a stale
claim. Project backlog is *not* one: an orphan todo lives in the todo
queue, and the nursery stopped alerting on it 2026-09-18. It is *derived state*: a pure function of the current DB,
raised by a background pass, not hand-authored.

Alerts exist so this telemetry has a home that is **not** the memory
kind. Mixing ops alerts into `memory` conflated them with reflective
*thought*, polluted the namespace, and (when a churning condition like
a spin loop is active) produced thousands of near-duplicate rows a day.
The `alert` kind dedups per *condition* and auto-resolves when the
condition clears.

## Shape

```
kind: alert                      # numeric id, NOT embedded
title='[<category>] <headline>'
alert_source='<producer>'        # e.g. nursery:spin-loop, sweeper, quota
fingerprint='<stable condition id>'
severity='info' | 'warn' | 'critical'
tags=[alert-state:open, alert-source:<producer>, severity:<sev>]
meta.rule_id='<registered failure id>'   # e.g. nursery:dead-worker/dead-worker:{host}:{process}
meta.subject_ref_id=<ref the alert concerns>   # optional
meta.seen_count=<passes that have seen it still open>
meta.resolved_at='<iso>'         # set when resolved
```

The **failure id** is `<source>/<fingerprint>` — `alert_source` plus
`fingerprint`, split on the *first* `/` (fingerprints may contain one,
sources never do). Every id belongs to a registered **rule**: a source
pattern plus a subject pattern (`watchdog:discovery/embed`,
`nursery:dead-worker/dead-worker:{host}:{process}`), with its meaning,
budget, owning service and a triage line. `get {"path": "alert/get", "id": "/rules"}` lists them all; `meta.rule_id` on a row names the one it
belongs to.

Alerts are **not embedded** — no `card_combined` chunk, so they never
reach `search {"like": "<like>"}`. Read them by tag / view / the web
tab, not by semantic neighbourhood.

## Health questions: read the panel, never improvise

"Is X healthy / up / working?" has one first move:

```
get {"path": "alert/get", "id": "/health"}                     # every check's verdict, one call
get {"path": "alert/get", "id": "watchdog:discovery/embed"}    # one failure id: open? recurrence? check verdict
```

`/health` is `health_digest`'s last eval (hourly snapshot, age shown)
with the cheap freshness probes re-run live — the same per-subsystem
states `/status` renders. Stale/unknown rows carry the check's detail;
`ok` rows are terse (id + severity + age) — a check's detail is one
single-id read away. Each line carries its failure id; follow it
with the single-id read, which answers **open / not open** (never
NotFound — "is it broken?" must be answerable "no"), `seen_count`,
first/last seen, **recurrence** (rows sharing the id; a fix is verified
when the id stops *opening*, not when one row is closed), the rule's
budget and triage line, and for a `watchdog:` id the check's own
verdict from the snapshot.

**Process presence is not health.** A hand-run `precis serve-embeddings`
idle-unloads (`PRECIS_EMBEDDER_IDLE_S`), so no process or loaded model is
normal there. The deployed embedder is worker-owned and resident, and
the worker restarts it through admission; a missing one raises
`nursery:worker-service-down` after ten minutes. On 2026-09-24 five agents
spent 40 minutes concluding "embedder offline" from `ps` while prod had
embedded 595 chunks in the previous hour; `watchdog:discovery/embed` was
`ok` the whole time. Throughput-and-backlog checks (the registry's idle-aware
budgets) are the test; `ps`, `/readyz` polling and log tails are
corroboration at most. Never report a subsystem down without its
failure id's state.

Between the header and the check rows, `/health` renders the composed
amber briefing (`health_digest.health_briefing`) as sections — the same
lines the morning brief's cluster-status lane narrates:

- `## attention` — warn-severity checks gone non-ok (live re-probes count;
  a degraded live row is the freshest amber)
- `## utilisation` — executors idle beside queued work (live probe; the
  snapshot's `lanes_idle_beside_queue` row stands in when it can't run)
- `## flow` — amber backlog / throughput / drain / queue checks
- `## waits` — todos parked on a dependency past the long-wait line

A section absent means nothing amber there; the green and info-severity
rows never appear in these sections (they stay in the check lists below).

## Reading (agent side)

```
get {"path": "alert/get", "id": "/health"}        # per-subsystem health panel (above)
get {"path": "alert/get", "id": "/rules"}         # the failure-id catalogue: meaning, budget, service, triage
get {"path": "alert/get", "id": "<source>/<fingerprint>"}  # one failure id: state + recurrence + rule
get {"path": "alert/get", "id": "/open"}          # currently-open alerts (acked ones listed with expiry)
get {"path": "alert/get", "id": "/recent"}        # recent (open + resolved)
get {"path": "alert/get", "id": 42}               # one alert + tags
get {"path": "alert/get", "id": 42, "view": "detail"}  # triage shape (below); 'full' is an alias
get {"path": "alert/get", "id": 42, "view": "context"} # detail + worker_logs window (below)
get {"path": "alert/get", "id": 42, "view": "links"}   # link graph to/from this alert
get {"path": "alert/get", "id": 42, "view": "raw"}     # verbatim record — every meta key (oversized values elide; "meta_key": "<key>" → one whole)
get {"path": "alert/get", "id": [42, 43, 44]}       # several at once: one summary block per id (≤50)
get {"path": "alert/get", "id": [42, 43], "view": "titles"}  # full titles, never cut; pages with a next: id list
get {"path": "alert/get", "id": [42, 43], "view": "detail"}  # the view maps over the batch (any single-id view)
search {"t": "alert", "q": "spin loop"}    # lexical over titles
search {"t": "alert", "tags": ["alert-source:nursery:spin-loop"]}
search {"t": "alert", "tags": ["severity:critical"]}
```

`view='detail'` (alias `'full'`) is the one-call triage shape: body +
`detail`, severity/source/state, `fingerprint`, `seen_count`,
`subject_ref_id`, `created_at`/`updated_at`/`resolved_at`, and the link
graph — everything a doctor/health-digest tick needs without stitching
together a bare `get` + `view='raw'` + `view='links'`.

`view='context'` adds the **worker_logs window** a triage used to need
raw SQL for: bounded log lines (80 max, secrets masked) around the
alert's first/last seen, scoped to the owning pass. The scope resolves
itself — the registered rule's service names the `pass`, `host`/
`process` come from the fingerprint's `{host}`/`{process}` subject vars
when the rule encodes them — and overrides are plain arguments of `alert/get`:

```
get {"path": "alert/get", "id": 42, "view": "context"}                          # ±10m, owning pass
get {"path": "alert/get", "id": 42, "view": "context", "host": "node1", "log_pass": "dispatch", "minutes": 60} # widen/steer
```

Empty means the guess missed the producer's pass — widen `minutes` or
name `log_pass`/`process` explicitly rather than reaching for psql.

Listing rows (`/open`, `/recent`, `search` hits) carry the web tab's two
lifecycle stamps beside the scaled `age` — `first_raised` and
`last_reported`, UTC to the minute (`2026-11-12 10:17Z`). `age` is scaled
(`43m`/`5h`/`3d`) off the last report, so a live alert raised today no
longer reads the same as one whose condition ended hours ago (gr648197).

Or browse the **Alerts** tab in `precis web` (`/alerts`) — open by
default, grouped by source, severity-sorted; `?state=resolved` shows
recent history.

## Triage

To close an alert by hand — its condition has actually cleared but the
producer's next pass hasn't confirmed it yet — either use the
**dismiss** button on the `/alerts` web tab or flip the tags:

```
create {"path": "alert/tag", "id": 42, "add": ["alert-state:resolved"]}
```

`alert-state:` is a mutually exclusive axis, like `STATUS:`: adding one
value replaces the other, so the explicit `remove=['alert-state:open']`
is optional (and still accepted).

`id=[42, 43]` resolves several alerts in one call and one transaction.
Both paths flip the state tag *and* stamp `resolved_at` in one
transaction (the dedup unique index keys off `resolved_at IS NULL`, so
the two must move as one — the handler syncs the column on any
`alert-state` tag edit). Re-opening a resolved alert by tag clears
`resolved_at` again, unless the condition has since re-raised as a
fresh alert — then the edit is rejected and points you at the live row.

Most alerts auto-resolve when their producer next runs and the
condition has cleared, so manual resolution is rarely needed.

**Resolving does nothing unless the cause is cleared.** The tag flips
one row; the condition that raised it is untouched, so the producer
re-mints the alert on its next pass as a **new row under a new id**
(resolving frees the `(source, fingerprint)` dedup slot, and the fresh
sighting inserts into it). Unless you actually fixed the cause — close
or unpark the todo `subject_ref_id` points at, mark the dark host
intermittent, land the change the detector flags — expect the alert
back within minutes. 2026-11-11: five alerts resolved by tag re-fired
within minutes under new ids (al635390-93, al635240) because the parked
todo and the dark host behind them were untouched. A re-fired alert is
a new row: it does not inherit the old row's ack.

**Acknowledge, don't resolve, a known-failing id.** To silence a
still-failing id for a while, ack it with a TTL:

```
create {"path": "alert/tag", "id": 42, "add": ["ack:6h"]}   # ack:<N>m|h|d, 1 minute to 90 days
create {"path": "alert/tag", "id": 42, "remove": ["ack"]}   # clear the ack
```

`ack:` is not stored as a tag: it sets `meta.acked_until` (the `/alerts`
tab's **ack 7d** / **unack** buttons do the same). A malformed or
out-of-range duration is refused with the accepted forms; a resolved alert
refuses an ack. `id=[42, 43]` acks several. An acked alert stays
`alert-state:open`: producers keep bumping `seen_count`, it still
auto-resolves when the condition clears, and it shows dimmed on `/alerts`
with its expiry. While acked it is left out of the nav badge, the
`alert_backlog_rot` check, the remediation router (which also closes the
tracker gripe it had filed) and the human asks queues (`reto-queue`); it
returns to them when the ack expires.

## Producers

`get {"path": "alert/get", "id": "/rules"}` is the live, complete list — every
rule any producer can emit, grouped by source. The families:

| source family | raised by | what |
|---|---|---|
| `watchdog:<group>` | `health_digest` (hourly) | slow-rot outcome checks: ingest, discovery (`embed`, `chunk_keywords` — idle-aware), reading, knowledge, autonomy, infra; derived `cadence` / `coherence` / `condition` groups |
| `nursery:<category>` | nursery (per minute, SQL) | spin loops, stale claims, dead/restarting workers, dark hosts, worker-owned local service down (`worker-service-down:{host}:{service}`), dispatch and embed-lane stalls |
| `review:empty:<reviewer>` · `review:tool-starved:<reviewer>` | LLM reviewer pass | silent-empty / tool-starved pass (config or credential failure shape) |
| `disk_check` · `quota_check:auth` · `budget` · `budget:quota` | per-host passes, the LLM breaker | disk under threshold, expired OAuth, spend cap / quota window hit |
| `local-first:escalation` (`{op}`) | local-first stats, after a helper call | more than 40% of an op's helper calls escalated to the paid model in 24h; one per op per UTC day; consider switching the op's set off |

## Producers — cadences and pass alerts

The scheduled passes and one-off sweeps raise into the same router:

| source family | raised by | what |
|---|---|---|
| `memory_recall` (`recall-dropped`) | weekly `memory_recall` cadence | k=5 recall on the packaged P4 question set dropped *significantly* on the questions shared with the last recorded score (total or native/mirror leg; a paired exact test on hit→miss vs miss→hit flips, so one-off flips and set edits are not drops; a score doc without per-question rows or a different k records but never alerts; advisory: kept out of the human decision queue; questions with no live, unsuperseded answer appear as stale in the alert detail and both CLI modes and are excluded from the score; edit `src/precis/data/memory_recall_set.json`, one entry per question, retarget `want`, list equivalent handles in `accept`, or drop the entry), or median index + fisheye+1hop estimated tokens rose >25% (`app_settings['memory_recall:last']`, prior runs in `history`; `precis memory index --set --curve` shows k=3/5/8/12 recall versus tokens, estimated by chars/4) |
| `quest_traps` (`score-dropped`) | weekly `quest_traps` cadence | the planted-trap quest fixture regressed: the frontier confirmed a planted untrusted row (stale-engine measure, swapped endpoint or absurd barrier), or fewer ticks filed an ask (`needs`/`reruns`) instead of proposing on the planted rows than the last recorded run (`app_settings['quest_traps:last']`, prior runs in `history`; the doc's `quest_id` names the dormant sandbox quest — its logbook carries each tick's reasoning) |
| `llm_tier_regression` · `watchdog:condition` (`llm-tier-regression:<tier>/<rung>`) | `health_digest` conditions probe, over `app_settings['llm_tier_regression:last']` written by the weekly `llm_tier_regression` cadence | a ladder offering's weekly gold-set pass rate (passed over attempted — errored tasks count) dropped more than `PRECIS_COND_TIER_REGRESSION_DROP` (default 0.05) against the last recorded run (`history[-1]` — prior runs in `history`), or a previously-scored offering came back void ("went dark": every task errored or unscored; void→void stays quiet, recovery auto-closes). Model, wire or provider drift — a silent model-id swap reads as a drop |
| `secret_check` (`failed:<name>`) | weekly `secret_check` cadence | the credential probe in `precis.secret_status` rejected a configured key — alert carries the name, HTTP status and key URL, never the value |
| `plan_dispatch` (`plan-moot:<root>`) | `plan_dispatch` tick | a plan closed itself as moot — its open nodes were set to `won't-do`; the detail says why, reopen the root if the call was wrong |

## Producers — slice host and other passes

| source family | raised by | what |
|---|---|---|
| `lane_health` (`slice-host-fault:{host}`) | `run_slice` launch setup | three launches failed in the worker's own setup (ops or clone dir, full disk, missing binary) within 10 minutes; the host is out of slice placement, rescue included, for 30 minutes and no todo is charged — fix the fault the detail names |
| `run_slice` (`kept:{host}` / `{folder}`) | the host's slice-folder sweep | a build or land attempt folder was kept because its work is not provably in the hub (a withheld push, a failed push, a scope the user manager still lists, or a folder the sweep could not drop); one alert per folder, clears when the folder is gone — read the folder on the named host, push its HEAD to the attempt ref or keep what is needed, then remove it |
| `run_slice` (`disk:{host}` / `{path}`) | the same sweep | the filesystem holding the slice folders passed `PRECIS_SLICE_DISK_WARN_PCT` (90%; pages at `PRECIS_SLICE_DISK_CRIT_PCT`, 97%); look for kept folders under the path or free the volume; clears once usage falls back under the warn threshold |
| `jobstarve` (`control:<executor>`) | `sweeper` | a control-class job (recurring/release-band) sat claimable past `PRECIS_CONTROL_STARVED_MINUTES` (default 15m) while bulk work holds the lane — check `claim.max_running.<job_type>` and the host's claimants ([[precis-job-ops-help]]) |
| `nanopub_ots` · `nanopub-demote` · `nanopub_mirror` · `watch:*` · `ingest:*` · `inject_scan` · `llm_reconcile:drift` · `scheduler` · `quest_tick` · `admit:oversize` · `fetch_oa:*` · `orcid_enrich` | their owning pass | one or two conditions each — see `/rules` |

The producer surface is generic (`precis.alerts.raise_alert`); a new
condition is a new registry rule plus a raise site — the registry's
totality test refuses an unregistered source. The LLM reviewers'
*digests* stay in `memory` (their output is *reflection*, not a
detected condition), but their failure modes DO raise alerts and
auto-resolve on the next real digest.

## See also

- [[precis-nursery-help]] — the detector pass that produces most alerts
- [[precis-health-digest-help]] — the hourly checks behind `watchdog:*` and `/health`
- [[precis-status-help]] — the human `/status` page and build-staleness checks
- [[precis-overview]] — the master kinds table
