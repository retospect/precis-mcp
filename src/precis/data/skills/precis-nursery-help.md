---
id: precis-nursery-help
family: work
title: precis — nursery detector of todo-tree incoherence
summary: tree-incoherence detectors — stale claims, long waits, stuck doable, spin loops, plan-tick spins, quest-loop failures — raised as alerts (orphans are detected but not alerted)
answers:
  - why did a nursery alert fire on my todo tree?
  - what does an orphan or stale-claim alert mean?
  - how do I tell if a worker is dead vs just quiet?
  - why is a leaf stuck in doable and not getting picked up?
  - what counts as a spin loop and what threshold triggers it?
  - what does a lane-skipping alert mean (a job_type that mostly cancels)?
applies-to: alert/get, alert/search (alert-source:nursery:*)
status: active
tags: [troubleshooting]
kinds: [alert]
---

# precis-nursery-help — tree-incoherence detectors → alerts

The nursery is the first of three review tiers (nursery / structural /
deep). It walks the todo tree (and the worker fleet) every pass,
surfaces local incoherence via SQL-only detectors, and raises a
`alert` per condition (see `precis-alert-help`), deduped per
*condition* rather than as a rolling digest. No LLM call. The only
proactive push is a one-shot Discord ping on a *new* `critical`
condition (a thrashing or dead worker); everything else stays
pull-only.

## Detector catalogue

| Category | Triggers when | Threshold |
|---|---|---|
| `orphan` | open todo whose top-level ancestor doesn't carry `meta.rotation_root=true` | — · **detected, never alerted** |
| `stale-claim` | leaf carries `claimed-by:*` older than threshold | 3 h |
| `long-wait` | todo leaf carries `waiting-for:*` older than threshold (`waiting-for:reto`, the human queue, exempt at this tier); on a `session-handoff` todo the detail says: audit its items, close it with an `answer:` comment if all are done, else re-file only the open ones as fresh todos and then close it. The 60-day backstop fires on any kind: any `waiting-for:*` incl. `waiting-for:reto`, a held `STATUS:blocked`/`parked`, or a live `blocked-by`/`blocks` dependency edge | 7 d · 60 d backstop |
| `stale-halt` | open todo leaf carries a legacy or contextless `halt:*` older than threshold — awaiting review, never retried; a `triage:` comment newer than the newest halt records the review and clears the alert | 14 d |
| `stuck-doable` | dispatch-candidate open leaf (`meta.executor` / `meta.llm_tier` / `OPEN:executor:*`), no claim, no doable-exclusion tag (`halt`, `waiting-for:`, `ask-user`, `child-failed:` — the shared registry), no blocker, >threshold old | 24 h |
| `stalled-recurring` | recurring's most recent spawned child has been open >1 h | 1 h floor |
| `child-failed-parked` | a todo parked on an open `child-failed:<job>` tag past budget | 6 h |
| `child-failed-final` | final-failed children, aggregated into one alert — fingerprint `child-failed-final:aggregate` | warn |
| `orphaned-coordinator` | an active coordinator whose newest loop failed >threshold ago and nothing re-minted — close or re-dispatch the parent todo | 6 h · **critical** |
| `spin-loop` | one `(ref_id, source)` emits >threshold `ref_events` in 24 h | 200 / 24 h |
| `plan-tick-spin` | a planner parent mints >threshold `plan_tick` jobs in 24 h without converging | 16 / 24 h |
| `quest-loop-failing` | a quest's `quest_tick` loop rests `STATUS:failed` >threshold times in 24 h (RC1 backoff throttles but can't fix a persistent break) | 3 / 24 h |
| `lane-skipping` | a job_type's runs are mostly `STATUS:cancelled` — the handler's deliberate-skip path became the lane's normal outcome, invisible to err/warn counts and `child-failed` | ≥10 cancelled and ≥5× succeeded in 24 h · warn |

`orphan` enforces the strategic invariant: every open todo must trace to
a `rotation_root` ancestor. It raises **no alert**: an orphan todo is
project backlog and already sits in the todo queue. The detector still
runs and logs its count per pass. `stale-claim` catches workers that
died mid-task. `stalled-recurring` surfaces a collision-skip pile-up: a
spawned child stuck open will silently prevent further ticks.
`spin-loop` is the only cross-kind detector — it scans `ref_events`
rather than the todo tree, catching a background worker that
re-claims the same ref every pass (a broken retry window, a no-op
outcome that never clears the claim predicate). `schedule:close` rows
are excluded from the count — they are per-tick lifecycle bookkeeping
(one per settled tick, gr601246), not re-claims; a healthy ~10-min
recurring would otherwise read ~288 events/24h and false-fire
(gr614724). The detail names the
source + last event + rate so triage starts at the worker. The same
loops are also surfaced on the web Status page's "Background health"
panel for pull-style monitoring.

## Detector catalogue — worker-health detail

| Category | Triggers when | Threshold |
|---|---|---|
| `worker-restart` | a `(host, process)` emits >threshold `worker: started` boot rows in 1 h (restart storm) | 8 / 1 h · **critical** |
| `dead-worker` | the continuous per-host daemon silent >threshold while its host is alive | 10 min · **critical** |
| `dispatch-stall` | `claude_inproc` jobs `STATUS:queued` >threshold with **zero** live-lease jobs running and **no** quota/window park pending (a `STATUS:waiting_time` row with `pause_parks` and a future `wake_when` is parked, not stalled — gr638954; the `budget` alert owns that page) | 15 min · **critical** |
| `embed-lane-stalled` | `embed_batch` jobs queued but none completed in the window — the in-proc embed lane is dark while looking clean | 60 min · **critical** |
| `unattributed-claimant` | a `claimed-by:` identity (e.g. a container id) with no `host_heartbeat` row claimed work in the window — a non-fleet worker is running | 25 d lookback · warn |
| `nas-denied` | a fresh `host_heartbeat` reports the NAS unreadable (EPERM) — every daemon on that host is locked out of the NAS | <5 min · **critical** |
| `host-dark` | a host's own `host_heartbeat` row is stale, bounded to hosts with recent activity, skipping a worker-less dev checkout (empty or zero-unit `worker_units`, no `activity`) — the complement of `dead-worker`'s `host_alive` gate for the case where a dead single-writer host takes its own heartbeat down with it | 10 min · **critical** |
| `kind-shrinkage` | a `(host, process)`'s registered-kind roster (`kind_provider`) lost a kind it advertised in an earlier boot — a broken handler import (missing/broken package) or a deliberate disable/removal | 30 d lookback · **critical** |
| `unadmitted-load` | a host's heartbeat census found a process group or container over the load threshold (512 MiB memory or 50% CPU) with no admitted holder (no `resource_slot_holds` pid or `job:<id>:<pgid>` group, no running job's `compute_handle`/`meta.container`/container `--name`, no init-managed service, admitted launch ancestor or reservation-backed `--bg` run receipt) for 2+ consecutive beats (gr647996 S7b); declare a standing resident via `census.resident.<host>:<owner>:<name>` (once per physical host covers every identity, gr829137; [[precis-job-ops-help]]) | <5 min · warn |
| `footprint-drift` | a holder's group memory exceeds admitted `mem_mb` × drift margin, or a `job_footprint_summary` key's RSS p95/p50 spread exceeds the size-driver bound (n≥20) — predictor feedback for gr647996 S2 | <5 min · info |

Both alerts use Darwin `top` physical footprint for census processes (`ps`
RSS fallback; other hosts use `ps` RSS).

The three **worker-health** detectors watch daemon liveness / work
flow, not the todo graph; together with `orphaned-coordinator`,
`nas-denied`, `host-dark` (NAS unreadable / heartbeat itself dark), and
`kind-shrinkage` (a host/process's registered-kind roster shrank) they
make up the `critical` categories (a new one fires the one-shot
Discord ping). `host-dark` is the deliberate complement to `dead-worker`:
a dead single-writer host's own heartbeat goes stale right along with
it, so `dead-worker`'s gate self-suppresses (one dead host must not fan
out into an alert per daemon it ran) and `host-dark` raises exactly one
critical for that case instead. `dispatch-stall` is the planner
single-point-of-failure guard: a `plan_tick` can only *execute* on one
designated agent host, so if that executor dies, 401s, or never starts,
jobs pile up `STATUS:queued` with no failure bubble and the planner goes
silently dark — the "nothing running with a live lease" gate catches
this even when the executor never started at all. These raise
alerts that are not scoped to a ref.

Recurring subtrees (children of a root carrying `meta.schedule`) are
exempt from the strategic invariant — they're scheduled work, not
strategic work. The Watches umbrella itself doesn't appear in any
detector.

## `worker-service-down`

A configured local service stays down for ten minutes across admission
waits or failed probes. Each service and host gets one critical alert,
even when its work queue is empty. Check the owning worker log for
admission waits, exit status, or a failed liveness probe. A successful
probe clears the outage.

## `lane-skipping` — a job_type whose runs are mostly cancelled

`STATUS:cancelled` is a handler's *deliberate* skip (a refused run, not
an error), so a lane that mostly cancels looks clean everywhere else: no
worker-log ERROR, no `child-failed` bubble. The detector reads the
`STATUS:` tag transitions of the last 24 h and fires one `warn` alert
per job_type — fingerprint `lane-skipping:<job_type>` — when cancelled
≥ 10 and cancelled ≥ 5× succeeded. A few skips beside a healthy success rate, or a
rarely-run lane, stays quiet. Auto-resolves when the ratio recovers; the
alert detail quotes the newest skip's `job_event` line so it names the
leg (token / daemon / image / timeout) the handler recorded.

## Where the findings land

Each finding becomes one `alert` (see `precis-alert-help`):

```
alert
title='[<category>] <headline>'
alert_source='nursery:<category>'        # e.g. nursery:spin-loop
fingerprint='<category>:<ref_id>'        # the dedup key
tags=[alert-state:open, alert-source:nursery:<category>, severity:<sev>]
meta.subject_ref_id=<the ref the alert is about>
meta.seen_count=<how many passes have seen it still open>
```

Severity: `spin-loop` / `stale-claim` / `stalled-recurring` → `warn`;
`long-wait` / `stale-halt` / `stuck-doable` → `info`. `orphan` keeps an `info` entry for
the day it is re-armed but raises nothing.

Read the current open set with:

```
get {"path": "alert/get", "id": "/open"}
search {"t": "alert", "tags": ["alert-source:nursery:spin-loop"]}
```

To triage one alert in a single call (body + severity/source/state +
fingerprint/seen_count + timestamps + links), use
`get {"path": "alert/get", "id": "<N>", "view": "detail"}` — see `precis-alert-help`.

…or browse the **Alerts** tab in `precis web` (`/alerts`).

## Dedup + auto-resolve

A condition is identified by `fingerprint = "<category>:<ref_id>"`.

* **Repeat sighting** of a still-open condition bumps that alert's
  `meta.seen_count` and `updated_at` — no duplicate row. This is the
  per-condition dedup that replaced the old per-digest fingerprint
  (which a churning spin-loop set defeated).
* **Cleared condition** — a finding that disappears from a detector's
  output auto-resolves its alert on the next pass (open → resolved;
  the row is kept for history, filtered out of `/open`).
* **Recurrence** raises a fresh open alert; the prior resolved one
  stays as history.

Empty findings still run the resolve sweep, so a fixed problem leaves
the open list promptly.

## Surfacing

Open nursery alerts show on the **Alerts** web tab (`/alerts`,
grouped by source, severity-sorted) and feed the structural / deep
reviewers' context. The web Status page's "Background health" panel
still computes spin loops + failed passes live (independent of the
alert rows). An operator preamble can read the open set via
`get {"path": "alert/get", "id": "/open"}`.

## What it's NOT

* Not a structural review — leaf-level pattern matching only.
  Branches missing outcome lines, sibling contradictions, the
  decomposition budget — those are the structural tier (every 6h).
* Not a deep review — no archive moves, no prune recommendations.
  That's the weekly deep tier.
* Not a worker dispatcher — the nursery describes; asa-bot
  decides whether to act on a finding when next chatting.

## Sibling per-host passes pointing here

Two small page-now passes document against this skill:

- `quota_check` refreshes each host's Claude OAuth utilisation snapshot
  and raises `quota_check:auth/<host>:claude-oauth` (critical) when a
  host's Claude Code subscription OAuth token (`sk-ant-oat…`) is expired
  or unreadable — agent ticks there fail until an operator replaces the
  vault token `CLAUDE_CODE_OAUTH_TOKEN` with a fresh `claude setup-token`
  value (see the alert's triage line). An Anthropic API key
  (`sk-ant-api…`) in that slot is refused on write.
  A store that refuses alert writes gets a logged warning instead of the
  alert; the snapshot is still recorded.
- `disk_check` raises `disk_check/<host>:<path>` when free disk on a
  watched path drops under threshold.

## See also

- [[precis-health-digest-help]] — the slow-rot, non-paging digest sibling
  tier — outcome checks, cadence staleness, registry coherence
- [[precis-alert-help]] — the `alert` kind (lifecycle, dedup, tab)
- [[precis-todo-tree-help]] — the tree shape + level gradient
- [[precis-decomposition-help]] — the GTD interrogation
- [[precis-recurring-help]] — `meta.schedule` + the Watches umbrella
- [[precis-auto-todo-help]] — `meta.auto_check` leaves
