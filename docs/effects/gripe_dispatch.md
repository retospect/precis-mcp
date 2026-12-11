# Production-Effect Note: `gripe_dispatch`

What `src/precis/workers/gripe_dispatch.py::run_gripe_dispatch_pass` touches on
production when the factory stop is lifted and a scheduler runs on the core
layout (`core.*` + `job.run`).

## Switches that light it

All four conditions must hold for the pass to perform writes on a host:

1. **Factory stop off** (`src/precis/workers/factory_stop.py::state`, consulted
   first in `run_gripe_dispatch_pass` before the enabled check and layout
   check):
   - `PRECIS_FACTORY` is not `off`, AND
   - no `service_config` row exists with `service = 'plan_dispatch'` and
     `prio = 0` on any host (`*` checked first).
   - While the stop is on, the pass writes nothing and returns a `BatchResult`
     carrying one `FactoryStop.stood_down(would, "dispatch")` line in
     `extra["stood_down"]`.
2. **Per-host `service_config` row** (`src/precis/workers/gripe_dispatch.py::SERVICE_NAME`,
   `src/precis/workers/gripe_dispatch.py::gripe_dispatch_enabled`):
   - A `service_config` row for `service = 'gripe_dispatch'` with `prio > 0`
     (exact host beats `*`; `prio = 0` or no row reads dark).
   - One production host already holds a live `gripe_dispatch` row (`prio = 1`),
     so lifting the factory stop while a scheduler runs on that host lights the
     pass immediately without another config change.
3. **Served kinds and job layout** (`src/precis/workers/gripe_dispatch.py::require_layout`):
   - `PRECIS_CORE_KINDS` includes both `gripe` and `todo`, AND
     `PRECIS_JOB_RUN=1` (all three on core, or none of them). A half-core
     configuration raises `LayoutMismatch` before any read or write.
   - When all three are on core, all content and job reads and writes stay on
     `core.*` and `job.run`; old content tables are never touched (uncached
     live GitHub ancestry checks during the moot sweep can also update
     `external_rate_limits`, noted below).
4. **Scheduler cadence running** (`src/precis/workers/scheduler.py::_run_gripe_dispatch`):
   - `Cadence(name="gripe_dispatch", interval_s=600, service="gripe_dispatch", claim_when_dark=True)`
     fires every 10 minutes.
   - Note: `_run_gripe_dispatch` invokes `src/precis/workers/todo_dispatch.py::run_todo_dispatch_pass`
     immediately afterward in the same cadence fire; `todo_dispatch` is gated
     separately by setting `factory.todo_dispatch.enabled` (default off).

## What the first pass touches (in execution order)

No LLM calls are billed by the pass itself (`spends=False`). Content and job
writes go through `core.*` (`core.record`, `core.tagging`, `core.link`,
`core.alias`, `core.state`, `core.event`) and `job.run`; uncached live GitHub
ancestry checks in the moot sweep can also update `external_rate_limits`:

1. **Moot CI-signature resolve** (`src/precis/workers/gripe_dispatch.py::resolve_moot_gripes`):
   - Finds live gripes in `DISPATCH_STATUSES` (`open`, `triaged`,
     `ready_for_fix`) carrying a tag in `CI_SIGNATURE_TAGS` (`origin:ci-watch`,
     `ci:nightly`), without `hold:no-autoclose`, whose newest `moot:` comment
     postdates the newest `triage:` comment and newest `STATUS` stamp, and whose
     `MOOT_RECHECK_META` (`moot_recheck_after`) has lapsed.
   - When the named sha is absent from the in-process cache
     (`src/precis/plans/gates.py::_ANCESTOR_CACHE`), the live GitHub compare
     check (`src/precis/plans/gates.py::_github_ancestor` ->
     `src/precis/plans/pr_class.py::_http_get` ->
     `src/precis/utils/http.py::with_backoff` ->
     `src/precis/utils/rate_limit.py::acquire`) acquires a `github` token,
     which can update `external_rate_limits`.
   - If the named commit sha is verified on `main` (GitHub compare API, else
     local `origin/main`): appends a `resolved: <sha9> (main, release pending)
     — moot: already fixed ...` comment and sets `STATUS:auto_verify`
     (`src/precis/todocore/verify.py::move`).
   - If neither source answers: stamps `meta.moot_recheck_after` for
     `_MOOT_RECHECK_HOURS` (1 hour) out
     (`src/precis/workers/gripe_dispatch.py::_stamp_gripe_if_moot`).
2. **Carried release-test gripe resolve**
   (`src/precis/workers/release_test_fixes.py::resolve_carried_gripes`):
   - Resolves open nightly `worker:ci_watch` pytest gripes whose latest report
     predates a green release's `release_tests_carried` receipt with a
     `resolved:` comment and `STATUS:auto_verify`.
3. **Lane/host failure breaker** (`src/precis/workers/gripe_dispatch.py::_run_breaker`):
   - On `PRECIS_JOB_RUN=1`: skipped with an info log (`lane_breaker` still reads
     old job rows); writes nothing.
4. **Stalled-chain sweep** (`src/precis/workers/gripe_dispatch.py::sweep_stalled`):
   - Finds unlanded parked chains with no live or held node anywhere in the
     plan, no open ask in the plan, and nothing moved for `STALL_HOURS_KEY`
     (`factory.gripe_dispatch.stall_hours`, default `DEFAULT_STALL_HOURS` = 6
     hours).
   - Under `plan_dispatch.TICK_LOCK_KEY` advisory lock, mints one `ask-user` +
     `showstopper` todo linked `blocked-by` from each build node, appends
     comments to the plan root and source gripes/todos, and updates
     `chain-stalls:<n>` (`STALL_TAG_PREFIX`). Chains are never closed.
5. **Enqueue existing unlanded chains**
   (`src/precis/workers/job_types/plan_dispatch.py::enqueue_roots`):
   - Under `TICK_LOCK_KEY`, runs
     `src/precis/workers/job_types/plan_dispatch.py::_step_dispatch` on
     existing unlanded chains returned by
     `src/precis/workers/gripe_dispatch.py::chains`.
   - Creates `job.run` rows (`state='queued'`) for doable unqueued nodes that
     pass params-schema checks and the job type's `validate_submit` guard
     (e.g. `src/precis/workers/job_types/run_slice.py::validate_submit`).
   - When a doable `run_slice` node hits a lane gap
     (`src/precis/workers/job_types/plan_dispatch.py::_block_lane_gap`) or
     routes to the coordinator
     (`src/precis/workers/job_types/plan_dispatch.py::_block_route`), mints
     one `ask-coordinator` + `ask-user` + `showstopper` todo under the plan
     root, links the node `blocked-by` that ask, and appends a comment on the
     node naming the ask.
6. **Unsupported-project skip notes**
   (`src/precis/workers/gripe_dispatch.py::_note_unsupported_projects`):
   - Appends one idempotent `dispatch: skipped unsupported project: ...`
     comment (`gripe_rules.PROJECT_SKIP_PREFIX`) to dispatchable gripes tagged
     with a project in `gripe_rules.ELSEWHERE_PROJECTS` (`autocatpath`,
     `catpath`) that have not yet been noted.
7. **Pick, route, or mint chains** (`src/precis/workers/gripe_dispatch.py::run_gripe_dispatch_pass`):
   - Computes free builder executor capacity and currently queued `run_slice`
     builds (excluding todo-sourced chains) via `build_queue_supply`: live hosts
     (heartbeat within `nursery.HOST_DARK_SILENCE_MIN` = 10 min) advertising
     `builder` with `job_ssh_node` enabled and not reserved, capped by
     `claim.executor_cap.ssh_node.<host>` and `run_slice` running cap.
   - Computes `slots = max(depth * capacity - queued, 0)` where `depth` is
     setting `factory.gripe_dispatch.queue_depth` (default `2`, floor `1`).
   - Selects release-waiver gripes (`WAIVER_TAG_PREFIX` = `release-waiver:` +
     `meta.release_waiver` object; skips `MIN_AGE_MINUTES` = 15 settle delay,
     filer trust, and `max_parked`) first, then ordinary gripes (settled
     `MIN_AGE_MINUTES` = 15 min, carrying one of `FIX_CLASS_TAGS`: `fix:code`,
     `fix:skill`, `fix:docs`, `fix:web`, `fix:mcp`, no `HOLD_TAGS`, no open
     blocker, no live holder, not cooling, not reserved by an active release).
   - For each pick:
     - **Held**: skipped with no write if `dispatch_blocked_by` finds a blocker
       linked since selection.
     - **Coordinator route** (`_route_to_coordinator`): if the report asks to
       write a deny path (unless tagged `ROUTE_BUILDER_TAG` = `route:builder`)
       or is prod-graph only, mints one `ask-coordinator` + `ask-user` +
       `showstopper` todo linked `related-to` the gripe, adds `hold:no-dispatch`,
       appends a `hold` event (`core.event`) and a `dispatch: routes to the
       coordinator ...` comment.
     - **Mint** (`mint_once` -> `mint_gripe_fix_direct`): under per-gripe
       advisory lock (`_MINT_LOCK_NAMESPACE`), re-checks `gripe_queue.holders`,
       mints a 5-todo `gripe-fix-direct` plan tree linked `related-to` the
       gripe (with `claim_band = "release"` for waivers), and posts one
       `dispatch: minted ...` comment. Three consecutive mint failures on the
       same gripe (`_MINT_FAIL_PREFIX`) trigger `_rescue_intake` (`rescue:intake`
       hold tag).
   - Finally calls `enqueue_roots` on all newly minted roots to queue their
     initial `run_slice` runs in `job.run`.

## Per-pass and total bounds

| Phase | Per-pass bound | Total bound across passes | Code anchor |
| --- | --- | --- | --- |
| Moot CI resolve | `50` gripes | Eligible moot CI-signature gripes (resolved moves to `STATUS:auto_verify`; unanswered waits `1 h`) | `src/precis/workers/gripe_dispatch.py::_MOOT_SWEEP_BATCH`, `src/precis/workers/gripe_dispatch.py::_MOOT_RECHECK_HOURS` |
| Carried release-test resolve | All matching open nightly test gripes | Open nightly test gripes covered by a green `release_tests_carried` receipt (moves to `STATUS:auto_verify`) | `src/precis/workers/release_test_fixes.py::resolve_carried_gripes` |
| Lane breaker | `0` on `PRECIS_JOB_RUN=1` (skipped) | `0` on `job.run` | `src/precis/workers/gripe_dispatch.py::_run_breaker` |
| Stall asks | `10` stalled chains | Stalled parked chains without an open ask (open ask suppresses further asks) | `src/precis/workers/gripe_dispatch.py::_STALL_BATCH`, `src/precis/workers/gripe_dispatch.py::DEFAULT_STALL_HOURS` (`6`) |
| Unsupported-project notes | `100` gripes | Eligible `ELSEWHERE_PROJECTS` gripes (idempotent `once_prefix` comment) | `src/precis/workers/gripe_dispatch.py::_note_unsupported_projects` |
| Release-waiver picks | `5` gripes (exempt from `max_parked` and `slots`) | Open unheld waiver gripes (minted `related-to` root or routed `hold:no-dispatch` prevents re-pick) | `src/precis/workers/gripe_dispatch.py::_WAIVER_BATCH` |
| Ordinary picks (mint + route) | `max(depth * capacity - queued - len(waivers), 0)`, or `0` if `capacity == 0` or `parked >= max_parked` | Eligible gripes, globally backstopped at `DEFAULT_MAX_PARKED` (`500`) parked unlanded gripe chains | `src/precis/workers/gripe_dispatch.py::run_gripe_dispatch_pass`, `src/precis/workers/gripe_dispatch.py::DEFAULT_MAX_PARKED` (`500`), setting `factory.gripe_dispatch.queue_depth` (default `2`) |

## How to run the dry run

No CLI subcommand wraps `gripe_dispatch`; invoke `run_gripe_dispatch_pass` with
`dry_run=True`. It works while the factory stop is on (reporting `factory_stop`
and `stood_down` alongside the preview) and from any host (reporting `enabled`
for the calling host, or pass `host="<agent-host>"` to check a specific host's
`service_config`), acquires no advisory locks, and writes zero rows to any
table:

```bash
PRECIS_CORE_KINDS=memory,todo,gripe PRECIS_JOB_RUN=1 \
  uv run python -c "
import json
from precis.cli._common import resolve_dsn
from precis.store import Store
from precis.workers.gripe_dispatch import run_gripe_dispatch_pass

store = Store.connect(resolve_dsn(None))
try:
    res = run_gripe_dispatch_pass(store, dry_run=True)
    print(json.dumps({
        'claimed': res.claimed,
        'ok': res.ok,
        'failed': res.failed,
        'report_only': res.report_only,
        'extra': res.extra,
    }, indent=2, default=str))
finally:
    store.close()
"
```

The returned `extra["counts"]` summarises the first-pass impact and the
corresponding lists name every id the pass would touch (`would_mint`,
`would_route`, `would_resolve_moot`, `moot_unverified`, `would_resolve_carried`,
`would_stall`, `would_note_unsupported`, `would_trip_breaker`,
`would_enqueue_roots`, `would_enqueue_builds`, `would_enqueue_asks`, and
`held`). Each entry in `would_enqueue_asks` carries `root`, `node`, `kind`
(`lane_gap` or `route`), `why`, and `effects`
(`["ask_todo", "blocked_by_link", "node_comment"]`).

Dry run stays strictly read-only (no advisory locks, no GitHub HTTP calls, and
no `external_rate_limits` token updates): moot SHAs are checked against the
in-process ancestor cache and local `origin/main` only, with any gripe needing
a live GitHub lookup reported under `moot_unverified`. Existing unlanded chains
are projected through
`src/precis/workers/job_types/plan_dispatch.py::enqueue_roots` with
`dry_run=True` (sharing read-only `validate_submit` checks while ignoring
`PRECIS_FACTORY=off`) so refused builds are excluded from `queued_builds` and
remaining `slots`, and predicted coordinator asks are surfaced in
`would_enqueue_asks`. Gripes predicted to resolve in the moot or carried sweeps
are excluded before selecting `would_note_unsupported` and intake picks.

## Production counts (pending console run)

Read-only `SELECT` statements to snapshot production counts before lifting the
stop are prepared in `scratch/effect-counts.sql` (to be run by console and
recorded here in a follow-up commit).
