---
id: precis-job-observe-help
family: work
title: precis — compute job types and the fleet /-views
summary: the compute-lane job types (struct_relax, pourbaix_bulk, surface_coverage_scan, sandbox_run, pathway/pcb/retrosynth lanes) plus the read-only /… views (/logs, /leases, /limits, /delta, /builds, /throughput, /cadence, /settings, /claim) on the job kind
answers:
  - which job types run compute or code, and on which executor?
  - how do I run a relax, a Pourbaix verdict or a coverage scan?
  - how do I run a sandbox build (sandbox_run)?
  - how does a quest get surface-coverage anchors?
  - how do I read worker_logs / what is the cluster doing right now?
  - is the external rate limiter pacing a provider?
  - what changed since the last doctor tick?
  - has a fix reached the fleet yet / which build is each process on?
  - is the fleet working or idle?
  - when does a cadence fire next?
  - is a live switch (app_settings / service_config row) set?
  - which claim.* overrides are set, vs the code defaults?
  - which standing residents has the unadmitted-load census been told to skip?
  - how many garden proposals were approved, rejected or held for a human?
applies-to: job/get, job/search, job/put
tags: workflow, verbs, troubleshooting
kinds: job
status: active
---
# precis-job-observe-help — compute lanes and the read-only `/…` views

The satellite reference for the `job` kind: the job types that run real
compute or code, and the `/…` introspection views answering 'what is
the fleet doing'. Submit/poll/cancel and the parent-todo contract
live in [[precis-job-help]] — every job type below submits the same
way (`create {"path": "job/put", "parent_id": "<parent_id>", "job_type": "<job_type>", "params": {"<key>": "<value>"}}`).

## Which job types run compute or code?
## Run a relax, a Pourbaix verdict or a coverage scan

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `struct_relax`      | `ssh_node`      | DFT/ML relax of a `structure` on a GPU node   |
| `pourbaix_bulk`     | `claude_inproc` | Bulk Pourbaix verdict (`dissolved` / `leached` / `transformed` / `oxidised` / `unmatched` / `stable`) for a candidate structure's host phase at a U/pH point and over a window, from Materials Project entries; written to the job's `meta.verdict`. Params: `candidate_ref`, `point` (`{U_RHE, pH}`), optional `window` (`{U_RHE: [lo, hi], pH: [lo, hi]}`), `ion_conc_M` (1e-6), `stability_tol` (0.1 eV/atom), `grid` (5). Fails `config` without `PRECIS_MP_API_KEY`. A bulk verdict is necessary, not sufficient: the surface can still restructure under bias. |
| `surface_coverage_scan` | `ssh_node`  | Surface-Pourbaix anchors + inner CHE sweep (slice 1): one MLIP model's ab-initio-thermodynamics coverage scan of a clean slab (catpath `coverage`: γ(θ) per adsorbate, default H/O/OH at 0.25–1 ML, (111) only), stamped with its footing (`meta.anchor_key`, `model`, `engine_version`, `corrections`), then pooled with every succeeded scan on the same `anchor_key` (one per model) into `meta.che_sweep`: the resting termination along U (V vs RHE), every boundary with `band_propagated` (anchor bars through the CHE; "add an anchor here") and `band_model_form` (spread across models; needs ≥2 scans) kept apart, `needs_anchor` ranked by the first. A pooled model whose recorded correction set is a strict subset of the others' is dropped from the sweep first — a mixed corrected/uncorrected band prices the correction, not the model form; dropped models land in `che_sweep.dropped_uncorrected` and the scan warnings (gr486949). Params: `config` (a catpath config, same shape as the pathway lane; `coverage` block defaults filled), optional `model_index` (0), `force_backend`, `target_node` (the GPU node), `point_U_RHE`, `window_U_RHE` ([-1, 0.5]), `grid` (151), `pH` (7, labels the SHE view only), `sigma_e_eV` (default = `config.search.energy_thresh`), `slab_extxyz` (injected slab, scanned since autocatpath 0.25.0; digest folds into `anchor_key`), `structure_ref` (the slab's structure ref — resolved + exported with `FixAtoms` when `slab_extxyz` is absent; refused if not a (111) slab or nothing frozen), `seed` (the engine's random draw — site order + adsorbate rattle — passed as `scan(seed=)`, recorded as `meta.seed`; a quest retry sets it to its generation so each retry is a fresh start; not part of `anchor_key`; an engine whose scan takes no seed runs unseeded and the event line says so). Refuses any facet other than (111). The stored sweep is read as a resting-state validity map by `view='pourbaix'` on `structure`/`quest` and the `/pourbaix/<handle>` page (slice 2). |

## Run a sandbox build — the `sandbox_run` job type

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `sandbox_run`       | `claude_docker` | Run an open-ended coding task (`mode:build`) or re-run a prior build's harvested tarball (`mode:run`, no claude/OAuth) in a throwaway, cgroup-capped container on an `agent_sandbox_host`. **Dark** — the `job_claude_docker` pass runs only where its `service_config` row (seeded from `agent_sandbox_hosts` group membership at deploy) has `prio>=1`; a human operator flips it live via the service-prio command. A put on a host without it queues a job nothing claims. Params: `mode` (`build` default \| `run`), `prompt` (`mode:build`, required), `artifact` (`mode:run` — a prior build's harvested `folder` ref id, required), `precis_access` (`none` default \| `read` — `mode:script` only, a per-run token'd read-only MCP (get/search/more) on a unix socket the script reaches through `/work/precis_client.py`, needs the `PRECIS_SANDBOX_READ_MCP` env flag on the daemon; `mode:build` refuses it), `target_node` (required — an `agent_sandbox_host`, never the agent-worker host), `resources` (required — `{'wall_seconds': <positive int>}`). Minimal build: `create {"path": "job/put", "job_type": "sandbox_run", "params": {"mode": "build", "prompt": "…", "target_node": "<sandbox host>", "resources": {"wall_seconds": 600}}}`. `validate_submit` rejects an unsupported `mode`, `precis_access:read` on `mode:build` or without `PRECIS_SANDBOX_READ_MCP`, `secrets`, a non-sandbox target, `mode:build` with no `prompt`, `mode:run` with no `artifact`, and (`mode:build` only) a missing `CLAUDE_CODE_OAUTH_TOKEN`. Recurring `mode:run` (e.g. a dated pipeline) just wraps the same params in a `meta.schedule` todo — no special-casing, see `precis-recurring-help`. `image` (`code-task:<git-sha>`, default `code-task:latest` — the ansible play's movable tag; per-job override via `params.image`) is pinned in the launch argv and recorded as provenance in three places: the job's `meta.image`, the terminal `job_summary` text, and the harvest folder's `meta.image`. |

## Compute lane + plugin job types

| `job_type`          | Executor        | What it does                                  |
|---------------------|-----------------|-----------------------------------------------|
| `pcb_place` | `job_inproc` | The enqueued `create {"path": "pcb/put", "op": "place"}` — the placement anneal and, with `placer='topo'` + `route=True`, the topo route; `op='route'`/`pcb_route` is retired (refuses; see `precis-pcb-help`) |
| `retrosynth`      | `ssh_node`      | Plan a retrosynthesis route to a target molecule on the compute lane (see `precis-rxn-help`) |
| `autocatpath_seed` | `ssh_node`     | One `(model, seed)` unit of an autocatpath pathway exploration; stashes the JSON partial for the sibling aggregate (see `precis-pathway-help`) |
| `autocatpath_aggregate` | `ssh_node` | Fold the seed fan-out's partials into the pathway's graph + pooled-uncertainty result on the pathway ref |
| `autocatpath_modes` | `ssh_node` | Measures the normal modes a stored vib-priced pathway lacks, from the relaxed geometries on its seed jobs, with a gpu slot. Stores the whole measurement on each seed job's `meta.partial.vib` and the modes on the pathway's `meta.results.thermo.state_modes`, so the kinetics sweep can vary T; `meta.modes_check` compares the re-measured `g` with the stored one. Minted by `create {"path": "pathway/put", "mode": "measure_modes"}` |
| `autocatpath_kinetics` | `ssh_node` | Kinetics refresh as a detached child (no worker thread held, no gpu slot): the TPD check, a kinetics re-solve on the current engine and the (T, p_total) mean-field grid over an aggregated pathway; stores the refreshed `meta.kinetics_v2` and `meta.kinetics_sweep` (optimum + competitive coverage map) on the pathway ref. Minted by the `autocatpath_aggregate` of a verify- or neb-tier pathway while the setting `pathway.kinetics_mint_enabled` is on (screening never mints), or by hand with `create {"path": "pathway/put", "mode": "recompute_kinetics"}` |
| `autocatpath_revalidate` | `ssh_node` | Re-validates a stored pathway result from its validation manifest on a CPU worker. It refuses with the mismatch named when the host's lock hash differs. Otherwise it re-runs the kinetics and sweep legs, judges drift per observable and appends the verdict to `meta.revalidation[<manifest_id>]` on the pathway ref. Job meta carries `verdict` and `complete`; `reproduced_partial(...)` with `complete: false` (relax/NEB and TPD not re-run) is not a validation. Only `create {"path": "pathway/put", "mode": "revalidate"}` or a direct job put mints it; nothing auto-mints it. It has no LLM executor |
| `autocatpath_explore` | `ssh_node`   | Legacy single-shot autocatpath run — still registered so pre-existing queued rows don't error-loop; nothing new mints it (superseded by the seed/aggregate fan-out) |
| `hexfold_relax`     | `ssh_node`   | Assembled-hexfold-block relax (hexfold H3): whole-block polish on a relax-ladder rung (`polish`, `ml` default) + `xtb` on H-capped buffer-frozen junction fragments (`fragment`, or `none`); the relaxed geometry becomes the structure's next version and per-mouth/per-seam strain before/after lands on `meta.generated.relax`. Params: `structure_ref_id` (required — a structure minted with junction bookkeeping), optional `on_version`, `polish`/`model`, `fragment`, `buffer_A` (12), `core_A` (4), `steps` (200), `target_node`. See `precis-hexfold-help`. |

## How does a quest get surface-coverage anchors?

Flag the quest `meta.surface_anchors: true`. The lane runs only on
`meta.quest_type` `"slab"` quests (the default; an edit may also set
`"molecular"`) — a flagged molecular quest silently mints nothing.
Each tick then mints one
`surface_coverage_scan` per live candidate that reached the `neb` rung
of the fidelity levels or sits on the merged Pareto front
(`precis.quest.surface_anchors`), submitting the candidate's
`structure_ref` through the job's own submit gate: the gate exports the
slab with its frozen bottom layers and refuses a non-(111) or unfrozen
seed, leaving a skip note and no job — fix the seed (freeze its bottom
layers) and the next tick retries. The harvest stamps `anchors_job_id`, `anchor_key`,
`anchors_footing`, `resting_termination_at_point`, `needs_anchor_top`
and a deferred `theta0_check` onto the candidate meta. `U_RHE`/`pH`/
`window.U_RHE` come from `meta.operating_conditions` when set; a
named-list recipe lives in `precis-pathway-help`.

## Read raw worker logs

To check progress without SSH, read INFO completion rows with
`id='/logs?handler=<pass>&level=INFO&payload=1'`. In SQL, select the pass with
`worker_logs.payload->>'handler' = '<pass>'`. Compare `duration_ms / claimed`
when `claimed > 0`, alongside `ok` and `failed`. In gr493236, a completed
pass claimed 32 jobs over about 3600 s, with a verify p95 of 25 s.
The completion showed the pass was making progress. Read `llm_call_log`
for per-call timings (`duration_ms`, `source`, `model`, `errored`).

At the deadline, the runner logs
`worker: <pass> ref-pass exceeded its <N>s deadline; abandoned (still running detached)`
(ERROR, `src/precis/workers/runner.py`). The thread can keep running after
the runner stops waiting. While it is still alive, subsequent cycles skip
the pass. The first skip logs
`worker: <pass> still running detached past its deadline; skipping this cycle`
at INFO. Use `/logs?q=detached` to find those messages.

`get {"path": "job/get", "id": "/leases"}` lists running jobs with lease stamps,
including the host, process, start time, and recorded lease deadline. Use
`id='/leases?host=<host>'` to filter by host. The view marks expired and
missing deadlines so you can spot leases that may need investigation.
Use `/logs?host=<host>` for the host's log history.

## Confirm a pass ran / failed without Bash

```python
get {"path": "job/get", "id": "/logs"}
# → last 24h, WARNING+, newest first — the default "what's wrong?" view

get {"path": "job/get", "id": "/logs?handler=dispatch&since=24&level=WARNING"}
# handler= takes the short pass name ('dispatch', 'embed', ...), the full
# dotted logger ('precis.workers.dispatch'), or the per-cycle
# `worker: <pass> claimed=N ok=N failed=N` INFO row's pass (payload.handler)
# — so level=INFO shows a quiet pass's heartbeat too

get {"path": "job/get", "id": "/logs?host=<db-host>&level=INFO&q=timeout&since=168&page_size=50"}
# host=, q= (substring on message), since= (hours or a duration, max one week),
# page_size= (default 100, cap 200; limit= the deprecated alias) all compose

get {"path": "job/get", "id": "/logs?job=jo123"}
# job= anchors on that job: its run window +-5 min on the host that claimed
# it (host= overrides); since= is ignored. Errors if never claimed.

get {"path": "job/get", "id": "/logs?process=precis-worker-agentlane"}
# process= exactly matches the PRECIS_PROCESS env the plist sets
# (NULL unless set); a host with several worker units needs it —
# host= alone can't tell them apart

# top-level q= works too (id's query string wins on conflict)
get {"path": "job/get", "id": "/logs", "q": "timeout"}
# filters are also real kwargs; bare since= numbers are hours
get {"path": "job/get", "id": "/logs", "handler": "dispatch", "level": "INFO", "since": 6}
```

Read-only view over the centralised `worker_logs` table (migration
0015) — the same table an operator reads via `precis logs` on the
CLI. The header states the resolved filter + UTC cutoff; each row is
`ts host handler LEVEL message`; the trailer says `N rows shown of M
matching`.

The runner logs one line per pass completion; a long pass is silent:
completion line is not liveness. Before calling a worker starved, read
unfiltered recent logs (include INFO, omit handler and message filters),
check the worker's age or restart, and list jobs leased to that host
(`id='/leases?host=<host>'` above).
A starvation claim needs a pass with known cadence that stopped meeting
it, corroborated by a condition alert.

A recurrence of a fixed flood or spin loop means older code is still
running somewhere: check the deployed sha and enumerate every worker
(see the `/builds` view below).

Executors that reclaim stale running jobs heal an orphan; the
`coordinator` executor does not reclaim stale running jobs itself.
The stuck-job sweeper can fail a coordinator orphan once its
`STATUS:running` tag is older than `PRECIS_STUCK_JOB_HOURS`
(default 1 h, minimum 0.1 h) and its lease deadline is absent or expired.
Look for `swept:claim-orphaned`. The sweeper uses the tag timestamp
(`ref_tags.created_at`), and this pass excludes executors that reclaim
their own leases (`src/precis/workers/sweeper.py`).
A worker restart mid-run can leave a coordinator job waiting for this
sweep. Its `meta.coordinator_state` checkpoint stays on the orphan and
requeue-from-checkpoint is future work
(`src/precis/workers/executors/coordinator.py`).
Do not restart workers mid-coordinator run; if a restart is unavoidable,
re-mint afterwards once the orphan is terminal.

Use `/logs?since=30m&counts=1` for a minute window and tallies by level
and handler across all matches. Add `payload=1` for scrubbed JSON on the
displayed rows.

## Read garden review counts

`get {"path": "job/get", "id": "/garden", "since": "7d"}` reads the
`graph-garden` / `garden-consumer` review ledger: proposed, approved,
rejected and held-for-human counts since the UTC cutoff, plus the
latest non-skipped `graph_garden` job with recorded results in that
window. Omit `since` for 7d; a positive age (`24h`, `14d`) or ISO UTC
timestamp works, as does `/garden?since=7d`.

These are dated ledger events, not current pending counts: an
approved proposal keeps its original event; held consumer rows are
separated from proposed; sampled reviewer actors are excluded. Read-only.
The same call reports `gardener: on|dark` and `cooling: yes|no`. For the
pending queue itself — review id, action, target, stale flag, hold and
next step per proposal — use
`get {"path": "job/get", "id": "/garden/proposals", "action": "merge", "limit": 20}` ([[precis-gardener-help]]).

## Is the external rate limiter pacing a provider?

```python
get {"path": "job/get", "id": "/limits"}
# → per named provider (s2, openalex, crossref, jlcpcb, ...):
#   `provider tokens=<avail>/<cap> refill=<n>/s
#   day=<used_today>/<daily_cap|->`, then `effective:`, `slots`, `state:`.

get {"path": "job/get", "id": "/limits?provider=openalex"}   # pin one row
get {"path": "job/get", "id": "/limits?hosts=1"}             # include host:<netloc> rows
```

Read-only view over `external_rate_limits` (migration 0121,
`precis.utils.rate_limit`) — the cross-host outbound limiter fetchers
like `fetch_oa` go through. `tokens` is the burst balance *right now*
(refill applied, clamped to capacity), so ~0 means the next call waits;
`day` is `used_today / daily_cap` (`-` = no daily quota lane).
`host:<netloc>` rows (per-host pacing, seeded by safe_fetch) hide
unless `hosts=1` or `provider=host:<netloc>`; the trailer is host-row
occupancy.

`effective:` is the resolved `EffectivePolicy`
(`precis.utils.outbound_policy`): `cls`, `rate` (`-` = rate-less),
`concurrency` (a `resource_slots` resource; `slots`
shows `free/capacity`), `max_wait_s`, `connect_s`/`read_s`/`total_s`,
`on_refuse` (wait/defer/fail), `retry`; `(layer)` names who set each
field (class/code/db/inferred/deadline). `state:` = `parked` (live
Retry-After/429 park), `last_used`, `refused_today`/`last_refused`.

Overrides (operator, no deploy — never hand SQL):
`precis limits set <row> --class|--max-wait|--connect|--read|--total|
--on-refuse|--concurrency RESOURCE|N [--clear FIELD] [--create]
[--dry-run]`; a bare N edits the hold row's `resource_slots` capacity.
A write audits to `worker_logs` and lands fleet-wide in ~60 s (30 s
TTL).

## Storage and health quick facts

```python
get {"path": "job/get", "id": "/facts"}
# → served code stamp, refs per kind (live), chunks + exact embedding
#   counts with coverage %, PDF count/bytes per role (paper, pres,
#   datasheet, ...), DB size, and the newest backup's size + age (both
#   nightly DB-node legs stamp app_state backup.last_run_at /
#   backup.last_size_bytes after each completed run; a leg whose last run
#   failed shows its own FAILED line from backup.<kind>.failed_at).
```

The "how big is the corpus" block the weekly report's quick-facts line
reads (gr593053) — one call, read-only, no Bash. Everything is SQL over
tables this server owns; the backup line says `no in-DB record` until
a leg stamps it, never a stale figure. Pair with
`get {"path": "skill/get", "id": "precis-status"}` for build staleness and
`search {"t": "job", "view": "count"}` for one-kind totals.

## What changed since the last doctor tick?

```python
get {"path": "job/get", "id": "/delta"}         # since the last succeeded doctor_tick
get {"path": "job/get", "id": "/delta?since=24"}          # or a window in hours
get {"path": "job/get", "id": "/delta?since=2026-10-22T06:00:00Z"}  # or an ISO cutoff
```

One read that answers "what moved since the last doctor_tick job ran":
`NEW ALERTS` / `REPEAT SIGHTINGS` / `PERSISTENT OPEN` (still open,
nothing new — the baseline-noise candidates) / `NEW GRIPES` /
`GRIPE COMMENTS`, each row naming the ref to drill into. The cutoff
comes from the last *succeeded* `doctor_tick` job's `meta.started_at`
(fallback: latest finished tick, then 8h ago). This is the
doctor's gather entry point — the static `/rules` catalogue and
unchanged threads don't need re-reading.

## Has a fix reached the fleet yet?

```python
get {"path": "job/get", "id": "/builds"}             # per host/process build, last 24h
get {"path": "job/get", "id": "/builds?since=168"}   # widen to a week
get {"path": "job/get", "id": "/builds", "sha": "<fix commit>"}
# ...and does each build CONTAIN that commit? adds contains_sha=yes|no|unknown
```

Every claim stamps the claiming worker's `version@sha` on the job
(`meta.lease_code`), so the jobs table records what code actually ran
where. Each row is
`host process version@sha jobs=N last=<UTC>`.

The stamp is taken at claim time — `/builds` shows what a process ran
on its last claim, not what it runs now; an idle lane keeps its
pre-restart build and `last=` still moves. An old build is "no claim
since the restart", not "deploy did not land" — the deploy's
post-bounce check (playbook 43) is the authority there.

A fix is live on a process when that process's newest build sha is the fix
or a descendant of it. Do not judge that by eye: pass the fix's commit as
`"sha": "<sha>"` (or `id='/builds?sha=...'`) and git answers per row —
`contains_sha=yes` (the build is that commit or descends from it), `no`
(it does not), or `unknown` when no checkout is reachable, a
commit was never fetched, or the row has no build sha. `unknown` is
"cannot tell", never evidence either way. Read per **process**, not per
host (a host can run several units — the `process=` caution above);
two builds in the window is a restart boundary — read the newest.
`precis-status` answers a different question (your own process's build,
which in a container is not the fleet's).

## Is the fleet working or idle?

```python
get {"path": "job/get", "id": "/throughput"}            # last 24h per host/process
get {"path": "job/get", "id": "/throughput?since=168"}  # widen to a week
```

Rows are `host process claimed=N succeeded=N failed=N running=N
last_claim=<UTC>`, from the same lease stamps as `/builds`; hosts that
heartbeat but claimed nothing show `claimed=0`. The trailer gives the queue
depth now by executor. Read the two together: no claims beside an empty
queue is a healthy idle; no claims beside queued work is the fault —
an executor whose claimable queue has aged ~15m+ with no claim and nothing
running shows as `lane alert: '<executor>' reads dark` there and on queued
job cards, with `outage refs:` naming the open alert/gripe that owns the
outage (or a prompt to file one). "Claimable" is what the lane's own claim
would take — on a parent-gated executor (`ssh_node`, `claude_docker`,
`devin_api`) a job behind a paused non-terminal parent counts for neither
the dark read nor the queue evidence that ties a `lane-parked:<lane>`
alert to the executor. Measurement only — no alert reads it;
GPU busy fraction isn't measured.

## When does a cadence fire next?

```python
get {"path": "job/get", "id": "/cadence/graph_garden"}   # interval, next_fire_at, last fire+host
get {"path": "job/get", "id": "/cadence"}                # every scheduler_leases row
```

Each recurring cadence holds a `scheduler_leases` row — the lease clock
the scheduler claims. `next_fire_at` in the past means due, not broken (any live
worker may claim it).

## Is a live switch set? — /settings

```python
get {"path": "job/get", "id": "/settings"}   # factory arming, effective flags, allowlisted live settings
```

`Factory arming` reports recurring schedules for `plan_dispatch`,
`release_poll`, `ci_watch`, `pr_poll` and `gripe_validate`, with their
`td<id>` handles and paused counts. `armed` means an unpaused recurring
todo exists, not proof that ticks run; a done tag alone does not disarm
cron. A dedicated plan tick can dispatch without a recurring todo.

The kill-switch line separates the shared dispatch hold from the switch
in the serving MCP process; worker environment state remains `unknown`.
The shared hold makes `plan_dispatch` and `ci_watch` read-only;
`release_poll` and `pr_poll` may still mint plans, and `gripe_validate`
is not kill-switched. Check activity:

```python
get {"path": "job/get", "id": "/logs?handler=plan_tick&level=INFO"}
get {"path": "job/get", "id": "/throughput"}
```

`app_settings` is the generic non-secret KV (a row IS a non-default
override — cadence knobs like `dream.min_interval_minutes`, budget caps,
marker snapshots); `service_config` is the per-(host, service)
run-control table (`prio` = live off/weight switch, `concurrency` =
in-pass fan-out, `expires_at` = reserve-mode clock). Deny-by-default:
only allowlisted key families render a row at all (the rest are a
withheld count), unknown key segments render as `<name>`, and values
render only as typed scalars (bool, number, timestamp, duration,
vetted enum word — anything else is `(withheld: string, N chars)`).
`service_config.host` is masked. The view is read-only; deploys,
restarts and secrets stay with a human operator. The Dark switches table on [[precis-status]] covers
only `enable_env` services.

Agent-settable bool flags (today `inbound_chase.enabled`; DB row beats
the env default, workers read it live) flip only after the user's
explicit in-session confirmation. Both set and revert require a reason,
a motivating ref, boolean `confirmed_by_user=True` and the user’s words.
History shows the last 10 changes with their timestamps and flag values.
The database audit receipt retains the actor, reason, motivating ref and
confirmation quote. Reverting an absent prior override restores the env
or compiled fallback. Rotating workers also require positive service priority.

```python
create {"path": "job/put", "id": "/settings", "key": "inbound_chase.enabled", "value": true, "reason": "...", "motivating_ref": "td489406", "confirmed_by_user": true, "user_said": "<their words>"}
create {"path": "job/put", "id": "/settings", "key": "inbound_chase.enabled", "revert": true, "reason": "...", "motivating_ref": "td489406", "confirmed_by_user": true, "user_said": "<their words>"}   # restores the previous value
get {"path": "job/get", "id": "/settings", "history": "inbound_chase.enabled"}
```

## Which claim.* overrides are set? — /claim

```python
get {"path": "job/get", "id": "/claim"}
```

The `claim.*` `app_state` knobs the claim substrate reads live
(`max_running`, `slicing`, `slice_s`, `executor_cap`, `reserve`), next
to their code defaults, plus live per-`job_type` occupancy for the
capped executors. A second section lists the audited standing
residents of the unadmitted-load census — every
`census.resident.<host>:<owner>:<name>` declaration with who declared
it and why (gr815430). The view lists every resident declared through
the setting; the legacy `PRECIS_CENSUS_EXEMPT` is not listed. What each
knob means and how to set it: [[precis-job-ops-help]].

## How healthy is the secrets vault? — /secrets

```python
get {"path": "job/get", "id": "/secrets"}
```

The stored credential check as counts, never names or values:
`secrets: N tracked — X ok, Y present, Z missing, …` over the
`StatusEntry.state` vocabulary (ok = probe-verified, present = set
but unverified, missing = absent, invalid = rejected, unknown =
inconclusive), plus when the hourly `secret_status` job last wrote
the snapshot and whether a re-check is queued. The web `/secrets`
page is the editor (same snapshot per row); this view is the
reportable one-liner.

## See also

- [[precis-job-help]] — submit, poll, cancel; the parent-todo contract
- `precis-pathway-help` — the coverage-scan recipe and pathway lane
- [[precis-pcb-help]] — the pcb place lane
- [[precis-rxn-help]] — the retrosynthesis lane
- [[precis-status-help]] — the build serving *your own* process
- [[precis-nursery-help]] — alerts
- [[precis-workspace-help]] — the workspace script loop a `sandbox_run` will execute
