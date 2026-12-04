---
id: precis-job-ops-help
family: work
title: precis — steer, cancel and unpark a job
summary: job lifecycle steering — cancel via tag, mint-time prio/origin classes, retarget a queued pinned job, claim.* operator overrides, extend a live job's wall budget, wake a waiting_time job, retry a failed job and clear child-failed parks; the STATUS: vocabulary and waiting_ask_user
answers:
  - how do I cancel a job that's taking too long?
  - how do I move a queued job to the front or reprioritise it?
  - how do I move a queued pinned job to another node?
  - how do I set or clear a claim.* operator override?
  - how do I declare a standing resident the unadmitted-load census skips?
  - how do I extend a live job's wall budget or wake a waiting_time job?
  - how do I retry a failed job and clear its child-failed tag?
  - what job statuses are there and what does waiting_ask_user mean?
applies-to: job/put, job/tag; todo/tag for child-failed parks
tags: workflow, verbs, troubleshooting
kinds: job, todo
status: active
---

# precis-job-ops-help — steer, cancel and unpark a job

Lifecycle operations on a `job` ref once it exists: the
`job/tag`-driven cancel, mint-time `prio=`/`origin=` scheduling,
`mode='retarget'`/`'setting'`/`'extend'`/`'wake'`/`'retry'`/
`'garden-reject'` modes,
sweeper guards, and the full `STATUS:` vocabulary including
`waiting_ask_user`. Submit shapes live in [[precis-job-help]];
reading the queue in [[precis-job-find-help]].

## Cancel a running job
## Stop a job that's taking too long

```python
create {"path": "job/tag", "id": 101, "add": ["STATUS:cancel_requested"]}
# worker SIGTERMs at the next safe point; final tag is STATUS:cancelled
# a still-queued (never claimed) job goes straight to STATUS:cancelled
# a parked job (STATUS:waiting_*) is cancelled where it sits by the wake runner
```

A detached `ssh_node` job whose process handle cannot be verified on its
node (missing launch identity — e.g. a handle minted before identity
stamping, gr572654) cannot be signalled: the row holds
`cancel_requested` while the plugin's poll follows the child to its real
outcome — a running `land_slice` ship still lands and notifies. Past
`meta.deadline` the row keeps following: the bound applies to the
compute, never to the record — a `cancelled` stamp while the ship ran on
is what dropped the land's post-steps (gr572654). Only a child proven
gone — its process slot recycled or the host rebooted — cancels after
the poll finds no outcome to record. The remote process is never stopped
by tagging alone.

Agents drive only these `job/tag` edges: queued|yielded ->
cancel_requested|cancelled;
running/submitted/waiting_* -> cancel_requested|failed; cancel_requested ->
cancelled. Any other STATUS (running, succeeded, queued) is
worker-owned and refused; re-run a failed job with `mode='retry'`.
Under a `plan:<id>` node the tick re-queues a cancelled job free —
`run_slice` and allowlisted read-only ops only (`ci_verdict_poll`). The
third consecutive cancellation holds the node for rescue ("automatic
re-queue limit reached"). A re-arm or `mode='retry'` on the newest
cancelled job resets the streak. A cancelled
`land_slice`/`release_*`/`pr_action` waits for the rescue pass.
Stop the node: `halt:`/`waiting-for:`, `STATUS:paused`, won't-do.

## Queue behind interactive work — prio= / origin=

Claim order is **class, then factory-pipeline ops, then jobs past the
class age threshold, then dispatch score, then the lane deficit, then
priority, then time queued** — `(class_rank, factory_pref,
aged_past_class_age, dispatch_score, lane_deficit, aged_prio,
queued_since, ref_id)`. Only a job carrying a `dispatch_score` enters
the age bucket, and its age counts inside its current class: a job that
was promoted starts that class fresh. Among jobs without a score, the
lane deficit and age decide. The
`queue:` lines on a queued job report position from the same rank keys
minus the deficit, so a shown position is advisory. Two mint-time
knobs (both are plain arguments of `job/put`):

```python
create {"path": "job/put", "parent_id": "<todo>", "job_type": "survey_extract", "origin": "background", "prio": 8}  # origin: scheduling class, human > agent > recurring > background; prio: refs.prio, 1..10 — lower = hotter (NULL reads 5)
```

* `origin=` overrides the context-derived class. An agent's put derives
  `agent` by default — batch work it fans out sits *in the interactive
  band*, ahead of every real background job. Pass `origin='background'`
  so interactive work always claims first. `origin='human'` is refused
  (authenticated web writes only), and a job parented on a coordinator
  job inherits the parent's class — a conflicting `origin=` refuses.
* `prio=` writes the `refs.prio` column (the 0014 scale: 1 preempts
  across *all* classes, 2 is the cron band, 5 the default, 8 commodity
  background). Inside a class, an aged job gains one prio band per
  ~10 min queued, so a high-number prio still can't starve — it just
  claims after fresher work first.
* Reprioritise a live job with `create {"path": "job/tag", "id": "<N>", "prio": 3}` — works
  on any non-terminal job (queued, running, `waiting_*`; the write
  lands on the row's next claim/re-queue). A terminal job refuses:
  nothing claims it again. `prio=`/`origin=` on `mode='retry'` /
  `mode='retarget'` / `mode='setting'` / `mode='wake'` /
  `mode='extend'` are refused — those verbs don't mint.

## Move a queued pinned job to another node

A queued job pinned by `params.target_node` waits for that node even when
another is idle. Move the pin (queued jobs only):

```python
create {"path": "job/put", "id": "<queued_job_id>", "mode": "retarget", "params": {"target_node": "<host>"}, "text": "<why>"}
```

It refuses a job that is not `STATUS:queued` or not pinned, a node whose
executor lane is retired, and a node that doesn't advertise every resource
the job requires. `text=` is required; the old and new node, the reason and
the actor land in a `job-retarget` event on the job.

## Set or clear a claim.* operator override

The claim substrate reads `claim.*` `app_state` keys live:
`claim.max_running.<job_type>` (per-host running cap, int 0..64 — `0`
suspends the type), `claim.slicing.<executor>` (bool),
`claim.slice_s.<executor>` (positive seconds),
`claim.executor_cap.<executor>` (per-host running cap for the whole
executor — `ssh_node` defaults to 8, absent = uncapped) and
`claim.reserve.<executor>` (JSON `{"<job_type>": <slots>}` of slots
inside the cap held back for those job types — a compute may not take
the last reserved slots; `ssh_node` defaults to
`{"run_slice": 1, "land_slice": 1}`, gr603792) and
`claim.footprint.<work>.cpu_milli` (positive int: the millicores one
factory launch of work class `slice`, `land`, `verify`, … reserves on
the host's spawn ledger; a bad value falls back to the code default and
one above 256000 clamps to it, gr741695; `dep_check` / `boundary_probe`
synchronous steps keep their own reservation). A run_slice claim the ledger refuses logs one INFO line per
job per 10 min naming host, work class and needed vs free units.

A second family rides the same door:
`census.resident.<host>:<owner>:<name>` declares one process or
container a standing resident of the physical host `<host>` names
(`unadmitted-load`, gr647996). `<host>` keys the declaring heartbeat
identity, but the ruling applies machine-wide: on a host that also runs
a `<host>-<user>` builder identity beside the deploy one, declare it
once under either and every identity's census honours it (gr829137).
The fields are `:`-separated because both
a hostname (`gate.local`) and a name may carry dots. `<owner>` is the
launching user (`*`
matches any owner), `<name>` the exact process `comm`, and the value is
`True`. A process group whose leader is gone has no reliable owner, so
only an owner-`*` rule can match it. A container carries no owner: use
owner `*` with the exact container name or the exact image string. The census reads it every heartbeat, so the ruling
applies without a worker restart. Withdraw with `unset`.

Set or clear them with
the audited setter — `reason=` is required and the change (who, old →
new, why) lands in `worker_logs`:

```python
create {"path": "job/put", "mode": "setting", "key": "claim.max_running.derived_drain", "value": 4, "reason": "<why>"}
create {"path": "job/put", "mode": "setting", "key": "claim.slicing.job_inproc", "unset": true, "reason": "<why>"}
# a person's own VM ruled a permanent resident (its sibling under
# another user still counts):
create {"path": "job/put", "mode": "setting", "key": "census.resident.gate:reto:com.example.VirtualMachine", "value": true, "reason": "<why>"}
```

The key must name a real job_type / executor (`claim.*`) or parse as
`census.resident.<host>:<owner>:<name>`, and the value the family
type (`census.resident.*` takes only `True`; the key is checked for its shape only, not against the registries). Writes are CLI-only: only the `cli` source may set or unset.
Web sources, every worker source (`precis-worker*`, `asa-*`), and calls
inside a background pass are denied.
Read the live overrides next to their code defaults with
`get {"path": "job/get", "id": "/claim"}` ([[precis-job-observe-help]]), which also
lists every resident declared through the setting with who declared it
and why.

## Sweeper guards — unschedulable, off-lane pins, control starvation

The `sweeper` also guards executability: a `STATUS:queued` job whose
capability requirements no live host advertises in `resource_slots`
(and no `params.target_node` pin falls back on) can never be placed —
it raises `scheduler/unschedulable:<job ref>` at warn, auto-resolved
when the job leaves the queue or the capability is advertised again.
If a host covered by `host-dark` last advertised the full missing token
set and matches any `params.target_node` pin, the job waits on that host
alert.
A job pinned by `params.target_node` to a host that still heartbeats
but no longer runs the executor's drain pass (it left the lane: ran
`job_<executor>` this week, silent past 4h, nothing leased there) fails
as infra, tagged `reaped:off-lane-pin`, with `meta.error` naming the
node; `sweeper/off-lane-pin:<node>/<executor>` opens at warn and
resolves when the pass runs on that node again. The sweeper also
watches for lane starvation: a control-class row — origin
`human`/`agent`/`recurring`, a release-band job_type, or unstamped
prio ≤ 2 — claimable on `job_inproc` for over
`PRECIS_CONTROL_STARVED_MINUTES` (default 15m) opens
`jobstarve/control:<executor>` at warn, auto-resolved when nothing
control-class waits past the bound (gr592211: a ~50-deep
`derived_drain` backlog occupied every in-proc slot, so `release_poll`
and `factory_rescue_tick` queued a full drain per turnover). The fix is
the per-host `claim.max_running.<job_type>` cap — `derived_drain`
defaults to 2 running per host — so the alert means the cap isn't
holding (check `get {"path": "job/get", "id": "/claim"}` and the host's claimants)
or the lane is otherwise wedged.

## Extend a live job's wall budget and deadline
## Give a running job more time without restarting it

An active job's kill bound is `meta.deadline` (stamped at submit/launch
from `params.resources.wall_seconds` + the executor margin). To give a
live job more time **without resetting elapsed time or restarting the
compute**, extend both stored fields in place — one job, or every live
job under a tree (`under=` resolves the same member+link set as
`search {"t": "job", "under": "<under>"}`):

```python
create {"path": "job/put", "id": "<job>", "mode": "extend", "seconds": 86400, "reason": "<why>"}
create {"path": "job/put", "mode": "extend", "under": "qu164903", "job_type": "autocatpath_seed", "seconds": 86400, "reason": "<why>"}
```

Each call adds `seconds` (1..604800 — a week; a bigger push takes a
second audited call) to the stored `resources.wall_seconds` and to the
existing `meta.deadline` — `old + seconds`, never `now + budget`, so
the deadline stays anchored at its original submit origin. `reason=` is
required; the actor, reason and old→new values land in a `job-extend`
event on each job. A terminal job refuses (`id=`) or is skipped and
named (`under=`); a live job with neither field has nothing to extend.
`under=` touches at most 64 live jobs per call — narrow with
`job_type=` — and refuses outright when the member/job resolution
itself truncates rather than extending a silently incomplete set
(narrow the root or use `job_type=`). The response lists every job's
old→new `wall_seconds` and
`deadline`; both fields also ride the `get {"path": "job/get", "id": "<N>"}` status
card as `resources.wall_seconds:` / `deadline:`.

## Wake a time-parked job now

`create {"path": "job/put", "id": "<N>", "mode": "wake", "reason": "<why>"}` re-queues a
`STATUS:waiting_time` job immediately, clearing its stale lease and recording
the caller and reason in a job event.
It refuses other statuses and mint arguments; use `mode='retry'` for a failed job.
Waits whose `wake_when.payload.why` contains `quota` or `pause` (case-insensitive)
are protected unless you explicitly pass `"force": true,
"reason": "<why>"`.

## Why is my hand-minted job queued forever?

A hand-minted job is never claimed while its non-terminal parent todo
carries an open exclusion tag. The set matches `view='doable'`: `halt`,
`halt:*`, `waiting-for:*`, `ask-user`, `ask-user:*`, `child-failed:*`,
`hold:no-dispatch`, or an unexpired `claimed-by:*` lease.
`STATUS:paused` is not in this exclusion set.

Symptom: `STATUS:queued` for hours, the queue hint says nothing is
running on the executor, no log line, and the job card does not name
the parent's tag. Inspect the parent before minting another job:

```python
get {"path": "todo/get", "id": "<parent>", "view": "raw"}
# Clear a failed-child park before minting (preferred: retry the failed job).
create {"path": "job/put", "id": "<failed_job>", "mode": "retry"}
# Manual alternative for a child-failed:<job> park:
create {"path": "todo/tag", "id": "<parent>", "remove": ["child-failed:<job>"]}
```

Retry details below cover `child-failed-final`; other exclusion tags
need their own hold resolved before minting.

## Re-submit a failed job
## Retry a failed job
## Re-run a job with a different model

When a job fails, its parent todo gets `child-failed:<job_id>`
tagged. The doable view excludes parents with that tag so they
don't keep getting re-picked. The sweeper auto-unparks bounded
(see [[precis-job-help]] §The contract), so manual retry is for
*now* rather than *eventually*
— and mandatory only once `child-failed-final` is latched.

Before calling `create {"path": "job/put", "id": "<failed_job_id>", "mode": "retry"}`,
verify that the root cause has cleared or that your retry settings
address it. For example, after a planner service outage, look for a
recent `plan_tick` with `STATUS:succeeded` on the affected route. If
the cause persists, the fresh attempt will fail again.

```python
# Option A (preferred): the retry verb. One call clears the bubble
# so the dispatch worker re-mints a fresh attempt on its next sweep
# (~1 min). The failed job stays for forensics. If the parent has
# also been terminally parked (child-failed-final latched by the
# sweeper), retry strips that latch too and resets the unpark budget
# in the same call — so this is the one recipe that unparks a
# child-failed-final leaf without knowing the tag names.
create {"path": "job/put", "id": "<failed_job_id>", "mode": "retry"}

# Change the model at the same time (opus | sonnet | haiku). This
# swaps the parent todo's meta.llm_tier before clearing the bubble,
# so the re-minted tick runs on the new tier. Only valid when the
# parent is an LLM-planner todo (already has meta.llm_tier set) —
# handy when a tick hit an AUP refusal or needs a stronger/cheaper
# model. The web Todo tab exposes the same thing as a "Retry" button
# (with a model dropdown) on failed job rows — turn on "+ show closed
# jobs" to see them.
create {"path": "job/put", "id": "<failed_job_id>", "mode": "retry", "model": "sonnet"}

# The parent's meta.llm_select pin (placement/thinking/effort/
# temperature) survives a plain retry — the ack names it when it
# does. A surviving placement='local' pin re-mints the same failure;
# override it in the same call:
create {"path": "job/put", "id": "<failed_job_id>", "mode": "retry", "placement": "cloud"}
# select={...} is the full-knob form; placement= is its one-key
# shorthand and wins the placement key when both are given.

# Retry rejects a job that isn't terminal (STATUS:failed/cancelled),
# an orphan job with no todo parent, and model=/select=/placement=
# on a non-LLM parent.

# Option B (manual equivalent): clear the bubble by hand. A failed
# child is terminal, so it does NOT block re-mint — deleting it is
# optional cleanup, not required.
create {"path": "todo/tag", "id": "<parent_id>", "remove": ["child-failed:<failed_job_id>"]}
# If the leaf is terminally parked (has child-failed-final too), you
# MUST remove BOTH tags in ONE call — removing child-failed-final
# alone does not stick: the sweeper re-latches it on its next cycle
# while the child-failed:<job_id> tag is still open and
# unpark_attempts is at the cap. Prefer Option A, which also resets
# the unpark budget; the manual two-tag removal leaves unpark_attempts
# at the cap, so one more failure re-latches child-failed-final
# immediately.
create {"path": "todo/tag", "id": "<parent_id>", "remove": ["child-failed-final", "child-failed:<failed_job_id>"]}
# (optionally) destroy {"path": "job/delete", "id": "<failed_job_id>"}
# Dispatch worker mints a fresh job on the next tick.
```

`idem_key` defaults to the link target so a stray duplicate submit
returns the in-flight job's id rather than queueing twice.

## Status vocabulary

| Tag                       | Meaning                                |
|---------------------------|----------------------------------------|
| `STATUS:queued`           | Filed, waiting for a runner            |
| `STATUS:yielded`          | Sliced job released mid-run; claimable |
| `STATUS:submitted`        | Handed to an external system (cluster) |
| `STATUS:running`          | A runner has claimed it                |
| `STATUS:succeeded`        | Finished cleanly; check `job_summary`  |
| `STATUS:failed`           | Exited without a usable result         |
| `STATUS:timed-out`        | Killed at its wall-clock deadline with the job type's timed-out verdict (`land_slice`); the plan tick parks the slice at the re-land ask |
| `STATUS:cancel_requested` | Cancellation in flight                 |
| `STATUS:cancelled`        | Runner stopped on cancel request       |
| `STATUS:parked`           | Killed for memory twice, waiting on its `memory_triage` verdict (below) |

(`STATUS:submitted` is used only by future cluster executors;
`claude_inproc` goes straight queued → running. A `coordinator` job
additionally parks at `STATUS:waiting_children` / `waiting_time` /
`waiting_ask_user` / `waiting_manual_kick` between slices — that's a
legitimate pause, not a stall; the `wake_runner` re-queues it when
the wake condition fires.)

## A job killed for memory — requeue, then park at `STATUS:parked`

A job whose run dies to the per-task memory cap (container OOM-kill,
exit 137) is not a failure: the first kill requeues it once with a
fresh launch and a footprint estimate bumped ×1.5 from the largest
of the previous estimate, learned p95, measured peak and attempt cap.
Admission uses `meta.footprint_req` where memory is advertised, and
operator ceilings still apply to the launch. The job gets a
`killed:memory` flag. The second kill parks it at `STATUS:parked`
(reason memory) and mints one independent `memory_triage` job (idem
`memory_triage:<job_id>`). That pass reads the run logs and decides:
too big for any box (the job is failed, `failure_class=too-big` — the
drop), a bug/leak/runaway (a gripe is filed with the evidence), or
unknown (an `ask-user` todo is minted and the job stays parked until
the ruling). Model pauses defer triage. An invalid reply or a router
error that cannot defer fails the triage job and records the reason in
the same deduplicated ask-user path. The wake runner completes
`STATUS:cancel_requested` on a memory-parked job without a wake condition.

## A coordinator job yields a pending question — `STATUS:waiting_ask_user`
## Why is this job parked waiting on me?

A `coordinator` job_type (long-running campaigns like `good_search`)
can pause on a human decision instead of failing or blocking: its
dispatcher tags itself with an open `ask-user:<phase>:<slug>` pattern
and returns `Yield(state=<checkpoint>, wake_when=WakeWhen('tag_cleared',
{'tag': 'ask-user:<phase>:*'}))`. The executor checkpoints that state
into `meta.coordinator_state`, sets `STATUS:waiting_ask_user`, and
releases the runner slot — parked, not stuck. `wake_runner` polls for
the matching tag to disappear and re-queues the job to `STATUS:queued`
so the next slice resumes from the checkpoint.

Answer the pending question by clearing the matching tag on the job
(`create {"path": "job/tag", "id": 42, "remove": ["ask-user:<phase>:<slug>"]}`) once
you've decided. This is the job-level sibling of the todo-level
`ask-user`/`ask-user:<question>` open tag a dispatched agent tags on
its own todo to yield the same way — see `precis-todo-tree-help`,
`precis-decomposition-help` for that path.

## See also

- [[precis-job-help]] — submit shape, dispatch recipes, failure-park contract
- [[precis-job-find-help]] — see the queue and read a job card
- [[precis-job-observe-help]] — `/jobs -v` placement reasons, `/settings`, `/claim`, the fleet views
- [[precis-todo-help]] — `child_failed` ledger, `waiting-for:` parks, leaf lifecycle
- [[precis-minter-help]] — how executor todos mint jobs
