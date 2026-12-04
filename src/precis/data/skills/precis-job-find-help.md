---
id: precis-job-find-help
family: work
title: precis — find and read a job
summary: read-side job listing — poll the queue by STATUS tag, jobs on a gripe/paper via link=, jobs under a quest/todo/board via under=, per-type counts via job_type=/group_by/since=, and one job's card (error:, queue: lines, meta.finished_at, result/transcript/run-files/geometry views)
answers:
  - how do I check what jobs are currently running or queued?
  - how do I list failed jobs or find jobs that need attention?
  - what jobs have run on this gripe / paper / parent?
  - which jobs belong to this quest / todo / board / structure?
  - why is a quest still awaiting a sim?
  - how many jobs of one type ran, finished or failed in a window?
  - how do I read the status, events and meta of a specific job?
applies-to: job/get, search t="job"
tags: workflow, verbs, addressing
kinds: job
status: active
---

# precis-job-find-help — find and read a job

The read side of the offline-work substrate: poll the queue, scope
listings by `link=`/`under=`/`job_type=`/`since=`, facet counts by
status, and read one job's card and run artifacts. Steering a job
is [[precis-job-ops-help]]; submitting one is
[[precis-job-help]]; the deeper fleet views (`/jobs -v`,
`/logs`, `/leases`, `/limits`, `/delta`, `/builds`, `/throughput`,
`/settings`, `/claim`, `/cadence`) live in
[[precis-job-observe-help]].

## What jobs are running right now?
## Show me the active queue

```python
search {"t": "job", "tags": ["STATUS:running"]}
```

## How long did a job run, and where?

Every terminal `STATUS:` (succeeded, failed, cancelled, timeout kill) stamps `meta.finished_at` (UTC), `meta.wall_s` (finished minus first claim; 0 if it never ran) and `meta.node` (the pinned `target_node`, else the claiming host). `get {"path": "job/get", "id": "<N>"}` prints them under `status:` alongside `updated_at` (the row's own timestamp — compare it to your clock when a card looks stale). A seed's compute dir is kept until that stamp lands.

## Show me everything queued up

```python
search {"t": "job", "tags": ["STATUS:queued"]}
```

`get {"path": "job/get", "id": "<N>"}` on a queued job adds `queue:` lines: its origin
class, its position in the executor's claim order (class, then
factory-pipeline ops, then jobs past the class age threshold, then
dispatch score, then aged priority, then time queued — advisory; the
lane-deficit share term isn't mirrored) with the per-class count of
rows ahead, what is running on that executor now, and holds it can see
(operator suspension, a `target_node` pin, a live lease). A queued
`run_slice` build held by the claim pass prints `queue: held — <reason>`
(`files overlap td<N>`, a `blocked-by` hold, or `source gripe gr<N> is
blocked-by <ref> (<status>)`) with no position line; held builds are left
out of other jobs' positions.

The card's status is verified against a fresh read before queue text is
rendered: when the row's real state moved on (claimed, parked, finished),
the card prints the fresh status or a `stale-read:` line instead of a
position — a terminal job never renders as queued (gr592853).

## Show me failed jobs
## Find jobs that need attention

```python
search {"t": "job", "tags": ["STATUS:failed"]}
```

## Show me a specific job
## How did this job go?

```python
get {"path": "job/get", "id": 101}
# → header + current status + summary chunk (when finished) +
#   recent job_event chunks
get {"path": "job/get", "id": "jo101"}  # the job's universal handle resolves the same way
```

A `STATUS:failed` card leads with `error:` — the one-line failure
reason (`meta.error`, else the newest `job_event` head; `retry_after:`
beside it when a transient backoff was stamped) — printed right under
`status:` so the card cap can't cut it on jobs with long event
timelines. The card hides any `job_event` chunk that starts with the
printed error. Use `view='raw'` for the full record.
`view='raw'` on a failed job leads with `failure:` — the reason's
last line, so a traceback-shaped `meta.error` shows its actual
exception rather than just "Traceback (most recent call last):" —
before the scalar block.

`view='error'` and `view='body'` both read as the default status card.

The `job_summary` chunk is the human-readable account ("Fix
landed on main at <remote> as abc123 (squash of gripe_42 onto
def456), confirmed by ls-remote. 3 files changed, 47 insertions(+),
12 deletions(-). Took 84s."), searchable via `search {"t": "job", "q": "<q>"}`.
`job_event` chunks (lease renewals, llm_output excerpts,
commit_made markers) are forensic; default search excludes them.
A `job_result` chunk (a job's structured deliverable — a ranking or
proposal JSON) shows as a capped head on the card;
`get {"path": "job/get", "id": "<job>", "view": "result"}` returns it in full.
`view='transcript'` is the compact forensic read (one line per tool
call + the final report); a paged full-transcript view is not
implemented — `view='raw'` is the only full-record read today (a
top-level meta value over 2000 chars elides behind
`"meta_key": "<key>"`).
A guessed spelling with one obvious reading is accepted with an
`interpreted:` line rather than refused (gr635827): `view='compute'`
is the card itself — its compute lines (`footprint:`, `node:`,
`wall_s:`, `executor:`, `wall_seconds:`) are the read callers wanted.

## A finished topo pcb job's run files — view='run-files'

A finished `placer='topo'` `pcb_place` job keeps its run artifacts
(`summary.txt`, `manifest.json`, `elites.json`, `pairs.json`,
`pins.json`, `placement.svg`) and the route-stage meta on its own
`refs.meta.topo_run`. Read them through the view — never by digging
`refs.meta` paths by hand (gr524274):

```python
get {"path": "job/get", "id": "<job>", "view": "run-files"}
# → file names + sizes, the summary text, the route meta
get {"path": "job/get", "id": "<job>", "view": "run-files", "file": "manifest.json"}
# → one file's content (JSON sorted, text/SVG verbatim, capped with a note)
```

An unknown `file=` refuses listing the available names; a job with
no `topo_run` gets a clear empty answer. For the board-side drill-down
(run pick, diffs) see `precis-pcb-topo-help` (`view='topo'`).

## A coverage scan's per-point geometry — view='geometry'

A `surface_coverage_scan` job on an engine with `keep_geometry`
(autocatpath >= 0.45) stores every scan point's final relaxed structure,
and for a failed point (unconverged, detached, placement clash) its relax
trajectory subsampled to at most 50 frames, as `scan_geometry` chunks
with the extxyz in a blob (gr540872). They are never embedded, never
summarized, and never shown on the default job card; read them here:

```python
get {"path": "job/get", "id": "<job>", "view": "geometry"}
# → the points: id, adsorbate, n, FAILED, stored parts + sizes
get {"path": "job/get", "id": "<job>", "view": "geometry", "point": "(111):O:4"}
# → that point's final relaxed structure (extxyz)
get {"path": "job/get", "id": "<job>", "view": "geometry", "point": "(111):O:4", "frames": true}
# → a failed point's relax trajectory (multi-frame extxyz)
```

Append-only: a re-run of the job adds new chunks and the newest record of
a point wins; an unknown point refuses listing the stored ids.

## What jobs have run on this gripe?
## History of fix attempts for a gripe

```python
search {"t": "job", "link": "gripe:42"}  # most recent first
```

## What jobs have run on this paper / ref / parent?

Same shape: `search {"t": "job", "link": "<kind>:<id>"}`.

## Which jobs belong to this quest / todo / board / structure?

`under=` scopes by the parent_id tree AND subject links — jobs under a
quest's todo tree, a coordinator's children, a board's build jobs.
`view='tree'` renders the hierarchy, `depth=`/`status=`/`since=` narrow:

```python
search {"t": "job", "under": "qu459585"}                # jobs beneath it
search {"t": "job", "under": "qu459585", "view": "tree"}   # the skeleton
search {"t": "job", "under": "qu459585", "view": "count", "group_by": "meta.job_type,state"}
search {"t": "job", "under": "qu459585", "status": "failed", "depth": 3}
```

The answer for "is the queue healthy *here*?" — never raw `refs`/`links`
SQL. `link=` stays right for jobs pointing AT a ref; `under=` is the
hierarchy question.

## Why is a quest still awaiting a sim?

```python
search {"t": "job", "view": "sim-queue", "under": "qu459585"}
```

Pass the quest as `under=`. The view includes queued, waiting and running
simulation jobs beneath the quest and its served structures, including jobs
under nested todos. Rows show the job's type, state, time in that state and
recorded blocking reason. The header reports when the quest's compute lane
is off. A row with “no recorded blocker” has no hold identified by this view.
Use `page_size=` and the returned continuation to see more rows.

## Jobs of one type — how many ran, finished, failed?

`"job_type": "<job_type>"` filters on `meta.job_type` — listing, count, and
`under=` all honour it, and `view='count'` + `group_by='state'` gives the
status facets ("minted/finished/failed since <t>"):

```python
search {"t": "job", "job_type": "graph_garden"}                 # list, recency
search {"t": "job", "since": "24"}                              # minted last 24h, any type
search {"t": "job", "job_type": "graph_garden", "since": "48h"} # one type, age spelling
search {"t": "job", "view": "count", "job_type": "graph_garden", "group_by": "state"}        # counts by status
search {"t": "job", "view": "count", "status": "*", "job_type": "graph_garden", "since": "2026-10-20", "group_by": "state"}                                    # in a window
search {"t": "job", "under": "qu459585", "job_type": "graph_garden"}
```

`status=` narrows to one STATUS; `since=`/`until=` bound `created_at`
(mint time) — an ISO timestamp or a span (`'30m'`/`'6h'`/`'7d'`/`'1w'` =
that long ago; a bare `'24'` = hours). A window with no `job_type=` and no
view lists jobs of every type minted in it — "what ran in the last day".
`q=` is title-lexical on this path, and `mode='lexical'` names its query
mode. This is the MCP answer for what used to need
`refs.meta->>'job_type'` SQL.

`sort='recent'` (alias `'recency'`) orders the whole filtered set newest
created first — `search {"t": "job", "job_type": "release_poll", "sort": "recent", "page_size": 1}` is the latest `release_poll` job,
`since='2h'` bounds it. A `q=` beside `sort='recent'` stays title-lexical;
without `sort=` the plain listing is last-touched first.

`since=`/`until=` work like `job_type=` on the queryless plain
listing too — `search {"t": "job", "since": "2026-10-20", "status": "*"}` is the same recency-ordered listing without a `job_type=`
filter (adding `q=` without `sort='recent'` makes it a ranked search and
`sort='relevance'`/`mode=` legal again). A bare `search {"t": "job"}` — no window, no filter — is the
same listing over every job: "what ran lately".

`view='parked'` lists jobs waiting on a clock or a lane (`STATUS:
waiting_time`): handle, job_type, parent, lane/node, wake time (UTC), how
long parked and the stored reason (`-` if none), furthest wake first. A
`!` row wakes more than a day out — "3 parked for more than a day" — so a
job parked into next year is visible: `search {"t": "job", "view": "parked"}`, narrowed by `q=`, `"job_type": "<job_type>"`, `page_size=`.

`view='count'` facet rows also name each group's newest/oldest member
(`jo<N>` + created bounds) — "when did the last <type> run, how far
back does the streak reach". The bare `group_by='job_type'` spelling
reads as `meta.job_type`, so
`"group_by": "job_type,state"` is the one-call diagnosis table
(counts by type × status, per-group span, error-heads trailer for
the failed rows — the fastest lane-health read). Facet rows page
like a listing: `page_size` groups per
page (default 10, raise it for the whole table — `page_size=100`
covers ~39 job types), `page` the window; rows past the page fold
into one `other: N groups, M jobs` tail naming the hidden groups,
and its `next:` is the next page's call.

For the *trend* behind the snapshot — minted vs terminal per day,
with mint→terminal percentiles per lane —
`search {"t": "job", "view": "flow", "job_type": "<type>"}`
(`precis-search-help`'s flow section).

## Count jobs by executor and state

```python
search {"t": "job", "view": "count", "group_by": "meta.executor,state"}
```

Each group shows a count and the newest and oldest job IDs.

## See also

- [[precis-job-help]] — submit a job, dispatch a todo to a lane
- [[precis-job-ops-help]] — cancel / retry / wake / extend a job
- [[precis-job-observe-help]] — `/jobs -v`, `/logs`, `/settings`, the fleet views
- [[precis-job-types-help]] / [[precis-job-factory-help]] — the `job_type` names
- [[precis-search-help]] — the general search surface
