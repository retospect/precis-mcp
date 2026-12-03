# Health digest ops — fire mechanics, check sources, routing, push, dead-man's-switch

When operating `health_digest` (me691477
Layer 2): running it ad hoc, understanding what each of its four check
sources actually watches, tuning the remediation-gripe router, changing
push policy, or setting up the external dead-man's-switch.

`health_digest` is the slow-rot sibling of `nursery` (`precis-nursery-help`):
nursery's `critical` severity class pages the moment a worker/dispatch
outage happens, but many outcomes degrade over hours-to-days with nothing
that urgent watching them (a discovery pass silently going dark, a
cadence that stopped firing, a registered pass with zero activity).
`health_digest` is the periodic, outcome-based digest that catches that —
SQL-only, no LLM anywhere in the module, so it still sends a plain
templated body when the LLM/agent fleet itself is down.

## Fire mechanics

Fleet-singleton via the `health_digest` **scheduler-lease cadence**
(`workers/scheduler.py` CADENCES, hourly, host-agnostic — any live worker
can win it, mirroring `cron_tick`/`watch_poll`). The `ServiceSpec` row in
`workers/registry.py` carries `ref_pass=True` with **no** `default_profiles`
(mirrors `dream_agent`) — it registers into the normal worker rotation only
for a manual/ad-hoc run:

```
precis worker --only health_digest --once
```

In production it fires once an hour, wherever the cadence lease lands.

## Four check sources, every fire

1. **Curated Layer-1 outcome checks** — ~13 end-to-end outcomes (papers
   ingesting, chunks extracted/embedded/keyworded/classified, news, morning
   brief cast, cast audio, card-forge, agent jobs completing, taproot
   edges, hosts alive, alert-backlog-rot), budgets seeded from the design
   doc's pulse-probe observations. `embed`/`chunk_keywords` are
   **idle-aware**: they read `precis.health_checks.compute_backlog_counts`
   — the same computation `/status` renders — so an empty backlog is `ok`
   regardless of batch age. With chunks pending, `embed` alerts if there has
   been no batch within 2h, gross drain time exceeds 2h, or the queue grew
   in both the latest 2h and the preceding 4h. Gross drain time is pending
   chunks divided by chunks embedded per hour. The pending counts are full `chunks`
   scans parked at most hourly in `app_state` (`backlog_count:*` keys,
   `precis.backlog_cache`); the panel shows each count's age, and
   deleting those keys forces a recount on the next read.
   `chunk_keywords`'s pending splits fresh (`keywords IS NULL`) from
   version/`content_sha`-stale re-derives: the net-rate ETA gate governs
   the fresh queue only — a `KEYWORDS_VERSION` bump re-derives the whole
   corpus as a deliberately months-long burn, which only has to keep
   moving (gr796455). The worker logs committed first writes as
   `fresh_ok` and re-derives as `rederive_ok`. The watchdog checks for
   a recent re-derive when only the background queue has work. Embeddings
   that arrived while a chunk still lacked keywords count toward fresh
   inflow even if that chunk has since drained.
   Older worker logs lack the queue fields. The watchdog needs a success
   from an updated worker to establish recent progress.
   `chunks_extracted` is body-row-only
   (`ord >= 0`, so a card_forge rewrite or a concept/glossary chunk write
   can't mask a stalled extraction pipeline) and input-aware: stale only
   when a paper landed past budget *newer* than the newest body chunk;
   quiet when no new paper is waiting (idle, not stuck). There is
   deliberately **no** curated row for `dream_agent` / `anki_sync` — a
   fixed budget here would contradict the derived cadence-staleness check
   below the moment an operator raises the live interval (dream's
   DB-overridable knob); cadence staleness is their only check, watching
   the resolved interval automatically.
2. **Cadence staleness (derived)** — every `scheduler_leases` row overdue
   past `interval_s + margin` (`margin = max(interval_s, 15 min)` — the
   floor is one slow worker rotation, see `_CADENCE_MARGIN_FLOOR_S`), including
   `dream_agent` / `anki_sync`. Zero per-cadence config — a cadence added
   to `workers/scheduler.py` is watched the moment it seeds its first
   lease row.
3. **Layer-2 coherence (derived)** — every registered `kind=PASS` +
   `ref_pass=True` `ServiceSpec` that resolves enabled (structural
   `default_profiles`/`enable_env`, or a live `service_config` prio
   override on any host) with **zero** `worker_logs` rows in its window
   reads "intended-on but silent". A row counts as the handler's
   activity by `payload.handler` (the minted BatchResult shape) or,
   payload-free, by its `pass` column — a cadence pass's own all-zero
   module cycle line is liveness too (gr557268). The window is 24h for
   rotation passes and `max(24h, 1.5 × interval)` for
   scheduler-cadence-fired ones (their only minted row is the per-fire
   liveness row — a flat 24h flapped ~1h/day on >24h cadences,
   gr551641). Straight from the registry × `service_config` ×
   `worker_logs` — a new pass needs **zero** edits here.
4. **Condition registry** (`workers/conditions.py`, spine Layer 2) —
   declarative probe rows under group `condition`: `pass-dead-on-host`
   (a handler silent past budget on ONE live host — a scheduler outcome
   row on any host, or a fresh `scheduler_leases` claim for a model-free
   cadence, shows it relocated; a spending cadence's claim does not count,
   since it advances before the daily-ceiling skip — per-`(host, process,
   handler)`, the resolution source 3 deliberately lacks; exact because
   every registered pass logs a `worker_logs` row every cycle),
   `rescue-pass-cadence` (fleet-wide SLO on sweeper/nursery/
   quest_loop_reconcile), `pass-wedged` (fresh heartbeat + stale
   `meta.activity.since`), `llm-degraded` (per model/transport/placement
   error rate), `dead-generation-claims` (epoch-dead claims outliving the
   claim reaper — the reclaim path's own watchdog). Findings with a
   whitelisted heal run through `workers/bounded_heal.py`
   (attempts/cooldown/cap-then-gripe); the only action is restart-once
   (`cap=1`), dark until `PRECIS_RESTART_ONCE_ENABLED=1`.

## Remediation router (Phase 2)

An open `watchdog:<group>` alert that outlives its class's **self-heal
budget** (`cadence` 6h · `coherence` 24h · `discovery` 12h · other outcome
groups 24h at `warn`, never at `info`; the `meta` group — alert-backlog-rot
— never gripes) is routed to **exactly one** `kind='gripe'`, tagged
`origin:health-digest-router`. Recognize one by its first body line:

```
watchdog-condition: <alert_source>/<fingerprint>
```

That marker is the dedup AND auto-close key: the router re-scans open
gripes for it every eval, so a repeat sighting never duplicates, and the
moment the underlying check goes fresh the gripe is auto-closed (resolution
comment + soft-delete). **Don't hand-close these against a still-stale
condition** — they'll close themselves when the condition actually clears;
fixing the *cause* is the useful act (each carries a class-specific nudge:
the exact toggle for config drift, the stalled host for a cadence, the
first stuck pipeline stage for a backlog). A stale `embed` finding (and its
gripe) also carries the §F culprit line — which stage of materialize →
`embed_batch` → slot-gated claim is stuck. New gripes are flood-capped at 3
per eval; the overflow files next hour.

## Push policy

A templated digest (`kind='message'` → `PRECIS_OPS_ALERT_TARGET`, the same
`pg_notify('precis.messages')` → asa_bot path `notify_critical_alert` uses)
goes out when:

* the **daily heartbeat** is due (`app_settings['health_digest:last_push']`
  older than 24h) — an all-green push ("✅ all green") IS the internal
  dead-man's proof the watchdog itself is alive, or
* the finding set just **degraded** (any check went stale this eval).

No push when everything's green and the last push was under 24h ago.
Body selection (spine Layer 3 cutover): a degraded/daily push carries the
**doctor's report** (`doctor_tick`'s per-day draft, `meta.author='doctor'`)
when one is fresh; on staleness, absence, or any lookup failure it falls
back to the pure string template — grouped, worst/oldest-first, age shown
— so the digest still sends when the LLM is down. The all-green heartbeat
is always the template (it is the dead-man proof, never LLM-authored).
Detection stays SQL-only either way.

## External dead-man's-switch

After every successful eval, if `PRECIS_DEADMAN_PING_URL` is set,
`health_digest` GETs it (via `safe_fetch.safe_get`, SSRF-guarded) —
healthchecks.io-style. Covers the one failure mode nothing DB-mediated can:
a total fleet/DB outage. Dark by default. See
`docs/runbooks/dead-mans-switch.md` for setup.
