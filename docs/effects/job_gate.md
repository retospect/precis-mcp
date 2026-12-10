# Job gate: production effect (gr8888537)

Every core write of the job kind (`src/precis/handlers/job.py`) passes the
content gate (`precis.content.gate`): read-only refusal, the surface's
disabled kinds, the shared tag rules, a per-id read judgment of every record
the write names or reaches (the request's credential included), then
`gate.check_write`. This note says what that changes on production (the
copied database, `PRECIS_JOB_RUN=1`) and for which callers.

## The four put modes (retry, wake, retarget, extend)

On production none of the four reaches its body, before or after this
change. `JobHandler.put` calls `_copied_put` first, and any `mode=` is
refused there as "not on the new layout yet" (pinned by
`test_views_left_for_later_refuse_by_name`, the `mode='retry'` case). The
gate calls in `_retry_job`, `_wake_job`, `_retarget_job` and `_extend_job`
run only on a legacy layout with `PRECIS_JOB_RUN=1` (development and tests),
and on production once those modes are ported. **Refused at restart because
of this change: nothing new.**

Callers of the four today:

- **Agents over MCP** (the precis-job-help and precis-job-ops-help recipes):
  already refused on production by `_copied_put`.
- **The web**: only retry, through the todo page's retry button
  (`src/precis_web/routes/todo.py`, runtime dispatch `put` kind=job
  mode=retry). It runs in the web process with no user scope and no
  credential bound, so the gate reads it as an in-process caller (credential
  None). Already refused on production by `_copied_put`. On a legacy layout
  it now also needs the parent todo to be a served kind.
- **The factory**: none of the four, and no job-handler verb at all. Its
  kit (`scripts/core-gripe-run --production`,
  `src/precis/workers/core_gripe_run.py`) uses a direct database connection
  under the kit's database role, with no MCP actor. It reads
  `jobapi.on_run()` and `jobapi.runs(...)`, cancels through
  `state_runs.cancel(connection, run_id)` (a direct store call), and ticks
  plan_dispatch passes scoped to one root. This change does not touch
  `state_runs.cancel` or plan_dispatch, so the factory's own retry and wake
  keep working: they never pass this door. A later change to either needs
  the factory's owner told first.
- **Workers in general**: the import contract "workers import store and
  utils, never handlers" holds; wake and requeue in workers go through
  run_state and wake_runner, not this door.

## What does change on production: submit and tag

Submit (put without mode) and tag are the two job verbs served on the copied
database; both now pass the gate. The principal is
`gate.principal(viewer=content_viewer(store))`, the one a Content door
builds: read_only from the process scope; owner from is_owner and the
principal source; disabled kinds from the surface; the credential the MCP
server's request guard binds (`tools.core.request_credential`). The web and
in-process callers bind none and read as unscoped. A request under a
personal principal, a kind gate or a scoped identity that reaches the door
without that binding is refused (Denied), as a Content door does.

Newly refused at restart:

1. **A read-only process** (`PRECIS_MCP_READ_ONLY`, `serve --read-only`, a
   deny list naming put): submit, tag and cancel are refused at the door.
   Before, only the verbs the deny list named were refused, by the runtime.
2. **Tag names**: the system-owned names (`consolidated`, `acquire`,
   `retracted-premise`, and the STALE/SRC/CACHE/DENSITY/AUDIT namespaces,
   which `Tag.parse_strict` already refused for jobs), and names with more
   than one colon or with whitespace (the shared `_relations._tags` rule
   every Content door applies; core itself accepts extra colons). Affects
   `tags=` on submit and add/remove on tag.
3. **Records a submit reaches**: the parent and the link target must be
   records the caller's own get would be given: a kind in
   `PRECIS_CORE_KINDS` (production: memory, gripe, todo) or a job, admitted
   by the request's credential, and not another owner's record of an
   owner_private kind (none today). A piece (a record of a type a document
   kind keeps, such as a paragraph) is judged by its root, read through the
   write's own connection. A submit parented on structure, cad, draft,
   quest, pcb, part, component or pathway, or linked to a paper or another
   unserved kind, now answers "not found". Those kinds are "not on the new
   layout yet" on production, so their flows (quest pourbaix and
   surface-anchor submits, web structure, drafts and papers submits) do not
   run there today.
4. **A surface that gates the job kind off**: every job write is refused at
   the door, a new job's submit included. Before, only the runtime's verb
   gate stood there.
5. **Runs without a record, under a credential**: a run with no core record
   gives a credential nothing to judge, so a caller bound to a credential
   (a slice) is refused it as missing (cancel, tag, wake, retarget, extend,
   retry), and an under= group leaves it out. Unscoped callers are
   unchanged. On production every run is recordless, so after this change a
   caller with a slice credential cannot act on any run. Nobody does today:
   only the claude_p slice adapter has MCP, and no chain prompt calls a job
   verb. A credential that names a run is the way to allow it later
   (gr8888667).
6. **An idem key carrying a credential** is refused: it is a lookup key
   compared as written, and masking would let two distinct keys collide on
   one stored key. An idem hit on a run the caller may not see is refused
   without naming that run.
7. **A requested STATUS:failed** judges the parent it bubbles to, under the
   caller; a credential that does not admit the parent is refused, and
   neither the run nor the parent changes.

Refusals disclose nothing: a run the caller may not name answers
`job id=N not found`, exactly as a missing number, before any status check
(extend on a terminal job, wake, retry or retarget in the wrong state, a
refused tag transition); the gate does not echo the backing record's handle.

Not a refusal: title, text, params, tag reasons, the share_key and the run
data are masked (`gate.masked`); params are masked before the mint stamps
copy values out of them. A job whose params legitimately carry a
credential-shaped string stores `<redacted:…>` in its place; no such job
type is known, and the runtime already refuses agent secrets in put text.

## First pass: production numbers

Read-only counts taken on production on 10 Dec 2026, before this change
lands:

| Number | What | Source |
| --- | --- | --- |
| 114 of 114 | runs in the last 7 days that have no core record (item 5) | coordinator, read-only SQL count over the run table |
| 166 | job-kind write calls in the last 14 days, all on or before 4 Dec (interactive sessions, the plan tick and one production tool); none since the 6 Dec copy | coordinator, tool-call ledger |
| 88 | job runs in the last 7 days, all with a todo parent (run_slice 74, land_slice 14), none parented outside the served kinds (item 3) | job-parents note on gr8888537, read-only SQL count (an earlier count than the 114, over its own 7-day window) |

Not measured: how many submits or tags carry a system-owned or multi-colon
tag name (item 2), an idem key with a credential (item 6), or a requested
STATUS:failed (item 7); how often a read-only process or a gated-off
surface calls a job write (items 1 and 4).

From these counts the parent rule (item 3) refuses nothing today, and binds
once job runs hang on paper or other not-yet-served records.

## The door the gate reads: a cast, not a typed seam

`gate.check_read`, `check_write` and the tag rules type their door as a
`ContentHandler`. A job is not stored through `ContentHandler`, so the job
kind declares its gates on `_JobDoor` and passes it through
`cast("ContentHandler", ...)`. The gate reads `type`, `comment_type`,
`owner_private`, `tag_rules`, `read_only_put`, `kept_types()`,
`_advisory_lock` and `_content()` off a door (and the door's class in
`check_read`); `_JobDoor` declares all of them. `_content()` is real:
`JobHandler._door(conn)` builds a door per judgment that holds the Content
the job write itself goes through (the same connection and transaction,
under the request's actor), so the gate reads the roots of reached pieces
through nothing the write could not read.

Nothing checks at type-check time that `_JobDoor` keeps up with the gate:
if the gate starts reading another attribute off a door, the job kind
breaks at run time and the job gate tests catch it, not mypy. The typed
seam is a `Door` protocol in `gate.py` typing `check_read`, `check_write`,
`readable` and `TagRule`; that is a change to the gate itself and is left to
its own review.
