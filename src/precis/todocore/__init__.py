"""The factory's reads and writes on core content, through mcp_dispatch_pg.Content.

Each helper takes a bound ``Content`` first and replaces one or more
``precis.todorows`` functions, which read the old content tables. A caller
moves to a helper only after ``scripts/todorows-diff`` shows the helper
answers as the old function did on the copied data (``precis.todocore.check``).
A ``todorows`` function is deleted with its last caller.

Helpers batch: one ``get`` for any number of ids. Most return ``Record``
values and plain Python values; a shared tuple adapter keeps the two plan
loaders and their comparison on the same row shape. Ids of things are the
old ``ref_id``s, which the copy kept.

Callers gate on the kind of the queried records, including gripe sources
whose targets are todos. Reads under old-table row locks stay with their
old-table writes until those locks and writes move together.

Plan templates choose the todo layout once per mint and borrow one worker
Content in one transaction. Core roots carry only ``plan-root``; children
inherit membership through parents. Metadata splits by ``read.STATE_KEYS``
and comments become pieces. Templates with old content readers refuse;
quest-linked mints also refuse because the quest logbook still writes old
chunks. A plain comment append needs no ordinal lock, but a check-and-append
marker keeps a core record lock to serialize concurrent dispatch ticks.
Old comment numbers (``hidden_comments``) are history and are not read: a
comment is hidden by its own record. Mint metadata stamps refuse null values;
the tick explicitly removes transient markers because Content removes null
keys rather than preserving the old merge's present JSON null.

``score`` follows the SQL arithmetic, including zero severity and future
age, rather than the older Python helper's clamps. ``writecheck`` compares
writers only on an explicitly enabled disposable database and rolls back
every old and core case separately; the read comparison remains read-only.

The plan tick reads todo paths through ``plan.subtree`` and attaches direct
child runs through jobapi. This keeps queue storage out of content traversal;
the tick retains its ten-edge limit and merges nested roots. Dead-root sweeps
retain their separate 25-edge limit. Root markers, release test reservations,
related gripe sources and their repeated-report clocks read Content; gripe
sources choose their own gate. Brief ordering keeps fractional piece positions,
and historical hidden chunk ordinals cannot hide new pieces. The read-only
``check`` harness alone imports the worker loader to compare both gates.

Tick writes borrow Content on one connection per unit; done receipts use
``mcp_dispatch_pg.event.event_put`` on the STATUS connection. Atomic tick
scopes pin that connection for nested template and writer checkouts. Ask mints keep
their parent and edges, omitting plan tags. A coordinator ask beside a root
task consequently loses that root's membership; host-gap asks already lived
outside plans. The tick refuses legacy STATUS-identity recovery, expired
gripe-lease scans, rescue-lane failover, source-chain split/refusal/close writes,
replacement brief posts and gripe resolution until those contracts have matching
core readers and writers. Recovery probes core candidates before refusing:
a step without a recovery candidate can finish. Other unported accesses refuse
where the value is needed, including containment edge identities, source holds,
job chunk transcripts, alerts and configured ops-message delivery. Source-free
builds pass the core ancestor/link preflight. The alert resolution scan still
refuses on an empty plan: its outstanding work cannot be known without the old
alert reader. A dark ops target keeps its no-op. PCB gate reads and submit
validators without a core contract also refuse before reaching old content.
Quest log annotations also refuse served plans instead of writing old chunks.
Release-scope and release-hold readers use core records and comments. Core todos
require job.run for a mint: the run, stale child-failed removal, todo audit event
and job events share one transaction. Failure bubbles use the plain child-failed
tag; retry mints also clear numbered tags left by earlier native writers.
Operator retries clear both forms too. Rescue transient holds resolve the
plain latch to the newest failed direct child in the plan's run projection.
Build review signals merge under the run
lock. Existing job-score writes refuse because a run's score is a queue column,
not an arbitrary content field. Native execution lanes come from run scratch
data; the fair-share key is a task class, not an execution lane. Core audit
events, comment attribution, tag
creators and clocks follow Content's own write contract.

Worker claims reuse the tick's started-slice and overlap projections on the
claim connection, together with the queued builds' plan and sequencing holds.
An orphan pending-land stamp cannot hold overlapping work because it has no
run history to bound the hold; only a hand session's pre-land stamp holds, and
only within HAND_LAND_HOLD_MAX_AGE. A live land job supplies its own evidence.
``claim`` follows raw parents through retired records for the plain ancestor
and source-hold projections, matching their old SQL. Gripe sources require their
own core gate. Source holds read related-to from
either end: core's related-to has no direction (the listed difference). Job events
and scratch metadata use job.run; gripe rollback uses the gripe writer.
Direct job STATUS writes and unmapped chunk kinds refuse at the write.
A freed lane's oldest parked waiter is marked lane_woken and requeued at
once, where the old update pulled its timer forward for the wake runner.

Slice runs and lands use the same kind gates for live todo fields, leases,
STATUS, metadata and body/comment reads. Run handoffs keep their job binding
on comment pieces and document positions keep their fractional ordering.
``write.burn_attempt`` locks the todo and increments ``factory.attempt``;
the brief readers project that state as the retry tag they already consume.
Slice status writes suppress a separate done receipt, as the old direct tag
writes did. Null outcome stamps remove transient keys on core.

Land submit validation advertises its core contract through JobTypeSpec, so
the tick can validate a core-ready job while refusing other validators.
Pending SHA gates follow plan tree membership, and gripe notices, resolution
and review follow-ups use the gripe gate independently. Pin exemptions and
pin completion refuse only after finding a pin record: the pin writer has
no core contract. The offline writer comparison alone imports slice workers
to compare their outcome effects on rolled-back sampled records.
Core lands hold the ship process's old notification scripts and apply their
effects through the lander's deferred notification path. Job sweep reads
retain the run's compute handle and lease, with transition clocks from queue,
claim, yield/wait and finish columns. A cancel request has no transition
clock, so its folder waits for queue settlement instead of an invented age.
Heartbeats advertise the claim holder to core so restart recovery precedes
lease expiry. Detached polling takes dead holders' runs before polling,
without the admission, pause or reserve gates for starting new work;
live peer holders retain their runs and compute reservations survive takeover.
Taken-over runs recheck operator reserve and the claim's record/parent pause
predicate every poll, including polls after this holder acquired the run.
While blocked they may harvest, stop at cancellation/deadline and settle, but
launch chokepoints park or veto every compute restart. Capacity is not part of
this veto; existing own-holder runs and old-layout polling retain their behavior.
Reclaims with provably live detached compute refund their crash attempt
before the poison check, using the old identity and deadline checks.
Rescue entry keeps the signature advisory lock and node lock through the
shared gripe lookup, tag, link and evidence writes. Core plan roots remain
unlinked so a later land cannot resolve the rescue gripe as its source.
Non-default repository lands refuse native runs before the unported per-repo
lease path. Exploration history probes native jobs, then refuses candidate
evidence because the old content-id scan floor has no run-id equivalent;
the existing best-effort picker retains its default model. An empty history
keeps its no-op. The tick already refuses unported source-chain writes and
validators, so those callers still cannot reach the old source writer.
"""
