---
id: precis-gripe-help
family: work
title: precis — the project's bug tracker
summary: bug tracking — file complaints, comment timeline, status workflow, resolution handoff
answers:
  - how do I file a bug without breaking my flow?
  - how do I check if someone already griped about this?
  - how do I find gripes that are open but untriaged?
  - how do I comment on or correct a gripe thread?
  - how do I mark a gripe ready for someone to fix?
  - how do I say a tree is working a gripe?
applies-to: get/search/put/delete/tag/link (kind='gripe')
tags: workflow, troubleshooting
kinds: gripe
status: active
---

# precis-gripe-help — file, find, and resolve bugs

Gripe is **the project's bug tracker**. File a complaint, find
existing ones, add context as comments, hand off to an agent to
prepare a candidate fix, close as `STATUS:done` when resolved
(`gripe/delete` only junk/test artifacts). Same surface for humans and LLMs.

The canonical address is the **handle** `gr<id>` (e.g. `gr42`) — copy
it from search/get output.

**Standing order — file at the point of friction.** When a call
errors or misbehaves, or a skill does not match the tool it
describes, file the gripe right then, without asking and without a
dedup search — `create {"path": "gripe/put", "text": "<command + expected + actual>"}`.
Triage merges repeats; the miss you do not file is the one nobody
fixes.

## File a bug I just noticed
## File friction without breaking flow
## Log something annoying I noticed in passing
## Drop a complaint about precis behaviour

Follow [[precis-notation-canon]] §“Dates and source lines” when writing a gripe.

```python
create {"path": "gripe/put", "text": "paper lookup hides near matches", "body": "Command: paper/get with id near-match-slug\nExpected: NotFound with near-match options. Actual: no options.", "tags": ["dogfood", "topic:paper"]}
# → created gripe id=42 (STATUS:open)
```

**Which project is it against?** `"project": "<slug>"` sets the
open `project:<slug>` axis — `precis` by default, but gripes against
anything can be filed (a gripe is against `precis` (default) or
`autocatpath` (the separate repository); `memory` marks a memory-content
complaint; an area of this repository is named with `topic:<area>`, not
`project:`). Omitted means `precis` — and no `project:` tag is
written, so the triage tick may *correct* a wrong default with a
`project: precis -> <slug>, because …` comment — but only to `autocatpath`
(code in that separate repository) or `memory`; any other slug it names
stays `precis`, and areas such as deploy, CI or platform go in `cluster:`.
A `project:` tag the filer set is never overridden.

```python
create {"path": "gripe/put", "text": "catpath import drops unicode filenames", "project": "autocatpath"}
# after the fact, same axis:
create {"path": "gripe/tag", "id": 42, "add": ["project:autocatpath"]}
```

Filter a project cohort — and `project='precis'` also reaches the
untagged-defaulted gripes (they read as the default):

```python
search {"t": "gripe", "project": "autocatpath"}
search {"t": "gripe", "project": "precis"}
```

File each pain point with the exact command, expected result, and actual
result; no diagnosis or proposed fix is needed. Dogfooding reports add
`tags=['dogfood', 'topic:<area>']`. A read-only agent reports `FRICTION`
with those details to its coordinator, who files it. If the brief forbids
filing, report a missing affordance as `MISSING AFFORDANCE: <what you needed>;
used <detour>`. The caller files it. Follow your handoff contract: keep any
required opening verdict first and any required final `tests:` marker last.
A title is optional: `title=` becomes the body's first line. The system tags it
`STATUS:open` automatically (a `friction`-tagged filing is held instead — see
"Show me the held friction filings").

A longer filing can split the way `todo` does: `text=` is the title /
first line and `body=` the details — they join as `text` + blank line +
`body`. `body=` alone is the whole prose, same as `text=` alone.

<!-- write -->
If you know which thread owns it, add `tags=['thread:<slug>']` with the
thread's slug. An unknown slug is refused and the refusal lists every
valid one. The thread's open gripes are listed from that tag, so tagging
is how a gripe gets onto its thread.
<!-- /write -->

Make the first line `Area: what's wrong`, under 60 chars. A longer first
line is shortened for the title (the ack shows it; the body keeps the
full text).
<!-- write -->
`create {"path": "gripe/edit", "id": "<N>", "title": "…"}` changes it.
<!-- /write -->

File freely: no duplicate search and no filing cap. The gripe-fix thread
deduplicates during triage. Quests file
their own too — a tick's `needs` lands as a `quest:<id>` +
`needs-tool:<tool>`-tagged gripe linked `blocks` → the quest; a repeat
sighting becomes a comment automatically.

Well-formed-but-useless results are friction too — empty labels,
placeholder text, an unhelpful default view.

<!-- write -->
Misled by a skill? Every skill ends with a ready-made line: add
`link='skill:<id>', rel='raises-concern-about'` to the gripe and say what
misled you, what is actually true, and where you checked. The skill then shows
an open-concern banner at the top until the gripe closes, and the fixer
is briefed with the skill file (`src/precis/data/skills/<id>.md`) and your notes.
<!-- /write -->

## A memory is wonky, inconsistent or unclear

File with `"project": "memory"`. Include Goal, Route and the claim
each route returned; name every involved memory and entity handle in the
text, and pass `link=` to create an edge. Link additional refs with `create {"path": "gripe/link", "id": "<gr>", "target": "<ref>"}`;
handles in gripe text alone do not create links. Say "Which is right: unknown"
when you only have a suspicion. The example is in [[precis-memory-help]],
"A recalled memory misled me". Add one `fix: me<N> (<what is wrong>)` line
per memory the gardener should review: handles named in the story alone
start no review (see "A memory complaint is a plain gripe").

The server adds `meta.route` from the session's last ten memory get/search
calls, with masked arguments. This is best-effort: unavailable call history
does not prevent filing, and the written story still supplies the goal.
The gardener is the fixer for `project:memory`, never the coder lane.
Triage judges project attribution; it does not send these gripes to a
coder. Use [[precis-fix-memory-gripe-help]] to replay the routes, classify
the disagreement, repair with a unique anchored `memory/edit`, record the evidence in the gripe, and
a read-back, and close or ask.

## Why was my gripe folded into another one?
## Recurring friction merges into a keeper gripe

**Recurring themes merge automatically** — filing stays exactly as
above; the tool does the matching. The text is checked against a
registry of recurring-friction themes. Exactly one match with a live
`theme:<slug>`-tagged gripe (the *keeper*) folds your filing into it as
a `+1 (<first line>): <text>` comment only when its project and cluster
tag sets match the filing's; the ack says so. No `project:` tag means
`project:precis`; a missing cluster only matches another missing cluster.
<!-- write -->
It names `"new": true` as the bypass if you meant a standalone
gripe. A keeper with a different project or cluster is only a suggestion:
the receipt says `Possible duplicate` and asks you to review before merging.
One match with no live keeper in the filing's scope tags the new gripe
`theme:<slug>`, making it that scope's keeper. Later filings with matching
scope can merge there even when an older keeper exists in another scope.
Minting and merging both need two distinct pattern
hits or a title hit; one incidental body hit files standalone. Filings
over 1,500 characters or carrying a `spec:` line never merge. A merge
echoes your tags in its comment and leaves keeper tags unchanged. A filing
carrying `thread:<slug>` only ever joins a scope-matched keeper inside
that same thread; without one it files separately without a theme tag.
Several matches file normally — the ack
lists them (add the one you meant as `theme:<slug>` yourself if you want
it on a keeper). Comments (`create {"path": "gripe/put", "id": "<N>", "text": "<comment>"}`) never match.
<!-- /write -->

```python
create {"path": "gripe/put", "text": "scripts/test <file> -q waits ~25s on container bring-up"}
<!-- write -->
# → NOT filed as a new gripe: merged into gr514478 (theme test-speed) as comment 1.
# next: repeat this put with "new": true
<!-- /write -->
```

<!-- write -->
**Observations** — friction worth recording with nothing to fix (a
one-off, already resolved): `"observation": true` files it
already closed — `STATUS:done` + an `observation` tag, with its own
`resolved: observation, auto-closed at filing` comment. Browse them
with `search {"t": "gripe", "tags": ["observation"], "status": "*"}`; reopen
with `create {"path": "gripe/tag", "id": "<N>", "add": ["STATUS:open"], "remove": ["STATUS:done"]}`.
<!-- /write -->

## Has anyone griped about this before?
## Find an existing complaint about X
## Search the bug tracker

```python
search {"t": "gripe", "q": "near-match suggestions"}
search {"t": "gripe", "q": "HNSW duplicates"}
```

Search to investigate existing context or deduplicate during triage;
filers do not search for duplicates. Body text and
every comment chunk are searchable — and `get {"path": "gripe/get", "id": "<N>", "q": "…"}` finds the matching passages inside one gripe (find-in-ref,
`precis-get-help`).

**`status='open'` means the live cohort** — every non-terminal STATUS
except `parked` and `held` (`open`, `triaged`, `fixing`, `ready_for_fix`, `in_review`,
`verify`, `auto_verify`, `user_verify`, `needs_spec`), not the
literal `STATUS:open` tag. It's also the implicit default on `q=`
searches, so a bare `search {"t": "gripe", "q": "…"}` searches the backlog,
not just the untriaged inbox. For the literal `STATUS:open` cohort pin
`tags=['STATUS:open']` instead. Queryless browse hides terminals the
same way, with status per row and an exact hidden count.
The response header names the default so it's never silent. Override it:

```python
search {"t": "gripe", "q": "X", "status": "wontfix"}  # one other cohort
search {"t": "gripe", "q": "X", "status": "*"}  # every status, no filter
```

`status=` takes ONE value — a gripe carries exactly one `STATUS:` tag, so
`status='open|triaged'` (or a comma list) is an error naming the valid
values, not a union filter. Run one search per value, or `status='*'`.
Valid: `open`, `triaged`, `fixing`, `ready_for_fix`, `in_review`, `verify`,
`auto_verify`, `user_verify`, `needs_spec`, `parked`, `held`, `done`, `wontfix`.

**Enumerating vs. searching — a trap.** Adding `q=` to a status/tag
filter turns a *complete enumeration* into a *ranked filter*: a gripe
must also lexically match `q` to appear, so the count can fall far below
the tagged population. To **count / list** the open backlog, use the
**no-`q`** form; a `q=` there answers "open gripes that mention X", not
"how many are open". When `q=` drops matches from a tagged set, the
header flags it (`⚠ N of M … also match q`) so the truncation is visible.

## Find gripes that are open but untriaged
## Show me the inbox of new gripes

```python
search {"t": "gripe", "tags": ["STATUS:open"]}  # untriaged only — a literal tag pin
get {"path": "gripe/get", "id": "/open"}  # the live cohort (all non-terminal), 20 per page
get {"path": "gripe/get", "id": "/open", "sort": "size"}  # same queue, re-grouped
```

Queryless gripe browse sorts by the shared **drain** order (gr595573 —
the same default the `/gripes` web view shows): the machine dispatch
score first (higher = hotter; a set PRIO multiplies it), then size
`s` < `m` < `l` < unsized, then oldest first within a size — the queue
that drains. Under the header
one line reads `N open · M older than 3d · oldest grX
(D days) · K more past this page`. `sort=` re-groups the queue — on
`search` and on the `/open` and `/wontfix` listings alike:
`drain` (default) | `prio` (hottest first — 1 … 10, lower is hotter,
unset reads as 5 — then size, then oldest) | `oldest` | `newest`
| `size` | `source` (human /
agent / watchdog) | `status`; the legacy `recency` (newest-touched)
spelling still works. A listing's next-page
call re-states the sort, so page 2 keeps the order page 1 picked.

Need every id in a filtered set — a triage pass, a batch `get`?
`view='ids'` renders one handle per line and nothing else, so a full
page never mid-elides under the result budget:

```python
search {"t": "gripe", "tags": ["STATUS:open"], "view": "ids"}  # gr… one per line
search {"t": "gripe", "q": "chase", "view": "ids"}  # ranked search too
```

`view='list'` is the same one-line-per-hit shape with the summary
first line beside the handle — `gr514477 enumerate open gripes` — for
triage reads that need the title, not just the id:

```python
search {"t": "gripe", "tags": ["STATUS:open"], "view": "list", "page_size": 100}
```

Search rows default to `cluster:` chips. Choose open-tag prefixes with
`"tag_prefixes": "thread,fix,reto"` on table or `view='list'`
searches. The same argument appends those chips to default batch
`get {"path": "gripe/get", "id": ["<gr>", "<gr>"]}` summaries; omission keeps the existing summary.

`"id_min": "<N>"` / `"id_max": "<M>"` bound any search to a
ref-id range — a lone bound is legal — so "open gripes filed since
gr514000" is `"id_min": 514000`. The range applies on the
listing views, `view='count'`, and ranked `q=` searches; a range
covering more than 20k live ids refuses on the ranked path (enumerate
it with `view='ids'` instead). It does not narrow a `link=` listing —
that combination is refused.

## Find gripes that are ready for a fix attempt

```python
search {"t": "gripe", "tags": ["STATUS:triaged"]}  # confirmed and unclaimed: the pick list
```

## Find gripes with a fix in flight

```python
search {"t": "gripe", "tags": ["STATUS:fixing"]}  # claimed, not yet on main
```

## Find gripes landed and awaiting verification

```python
search {"t": "gripe", "tags": ["STATUS:auto_verify"]}  # on main, the deploy check closes it
search {"t": "gripe", "tags": ["STATUS:user_verify"]}  # on main, a human checks it
```

## Find gripes waiting on a spec

```python
search {"t": "gripe", "tags": ["STATUS:needs_spec"]}
```

Triage parks a size-L or `fix: spec` verdict here only when the gripe
thread (body or live comments) records no spec. A line starting `spec:`
or `spec (` counts (so does a retired backlog spec path); one posted while
triage runs counts too.

## Find gripes marked won't-fix

```python
search {"t": "gripe", "tags": ["STATUS:wontfix"]}
```

## Show me the held friction filings

`STATUS:held` is the friction-report holding lane (gr764123).
Write-capable filings use the `friction` tag. The read-only
`PRECIS_FRICTION_REFLECT` footer prefixes its report with `friction: `
so ordinary read-only gripes can still file directly into `open`.
Held reports are searchable and stay off the open queues.
The `gripe_triage` sweep groups reports that name the same tool or
skill and have similar bodies. A group releases to `open` once reports
from 3 separate runs land inside 30 days, else it closes `wontfix`
quietly. A released keeper continues to count matching reports until
it closes or is retired. Members of a group carry
`cluster:friction-gr<keeper id>`; the keeper carries `friction-group`
plus `meta.friction` (count, runs, outcome).

```python
search {"t": "gripe", "status": "held"}           # the held shelf
get {"path": "gripe/get", "id": "/held"}                 # same list, browsed
search {"t": "gripe", "tags": ["friction-group"]} # group keepers only
get {"path": "gripe/get", "id": "/stats"}                # the measure — its last
# line reads filed · released · aged out + junk rate (aged out ÷ filed)
```

## Park a gripe until something happens
## Show me the parked gripes

`STATUS:parked` shelves a gripe off every open queue — `/open`, the
live cohort and the open-count lines all skip it — until its wake
condition is met; the `gripe_parked` pass (every ~48 h) then flips it
back to `STATUS:open` with one `unparked:` comment. Parking **requires
the condition** — `until` as a dict `{type, value, note}` or a
shorthand string:

```python
create {"path": "gripe/tag", "id": "<N>", "add": ["STATUS:parked"], "meta": {"until": {"type": "ref_done", "value": "gr123"}}}
create {"path": "gripe/put", "id": "<N>", "tags": ["STATUS:parked"], "until": "td456"}
create {"path": "gripe/put", "id": "<N>", "tags": ["STATUS:parked"], "until": "2026-12-01"}
# spec_landed's value is a graph handle — the spec root or its plan
# todo (specs live in graph memory; there is no repo path to name).
# On gripe/put the condition rides in `until` — `meta` is gripe/tag's carrier:
create {"path": "gripe/put", "id": "<N>", "tags": ["STATUS:parked"], "until": {"type": "spec_landed", "value": "me<spec root>"}}
get {"path": "memory/get", "id": "me<N>"}             # the spec root, names its plan todo
get {"path": "todo/get", "id": "td<N>", "view": "tree"}  # the plan and its slices
```

Condition types: `ref_done` (gr/td handle; met when that ref reaches a
terminal STATUS), `sha_in_prod` (a hex sha; met once it is in the
recorded prod head), `spec_landed` (a spec root `me<N>` or its plan
todo `td<N>`; met when the todo reaches `STATUS:done` — the slice
landed; `won't-do`/`auto-timeout` do not count — with `me<N>` resolving
through the spec's `plan-of` link, so
the wake pass evaluates it from the DB), `date` (ISO-8601; met at that
UTC instant),
`text` (free
text — the cheapest tier judges met/not_met/unsure from the newest
comments; unsure = not met). Shorthands: `gr<N>`/`td<N>` → `ref_done`,
`me<N>` → `spec_landed`, a 9–40-hex sha → `sha_in_prod`, an ISO date →
`date`, anything else →
`text`. `get {"path": "gripe/get", "id": "/parked"}` lists the shelf with each
condition and parked age; `create {"path": "gripe/tag", "id": "<N>", "add": ["STATUS:open"]}` unparks by hand.

To defer a todo, use `STATUS:paused`. A todo handle in a gripe's
`until` condition is the wake target. Record the decision and clear
any answered review tags on the todo in the same call:

```python
create {"path": "todo/put", "id": "<T>", "text": "Deferred pending the next review", "tags": ["STATUS:paused"], "untags": ["reto:ask", "waiting-for:reto"]}
```

Resume the todo with `create {"path": "todo/tag", "id": "<T>", "add": ["STATUS:open"]}`.

## Show me a specific gripe
## Read a gripe with its comment thread
## What's the full thread on this bug?

```python
get {"path": "gripe/get", "id": 42}
# → the depth-1 fisheye: title + body, then its neighbours grouped by
#   relation (`### Step 1 via …`), then the five newest comments.
#   A list of ids reads view=full for each.
get {"path": "gripe/get", "id": 42, "view": "fisheye", "depth": 1}  # the same read, spelled out
get {"path": "gripe/get", "id": 42, "view": "body"}  # the body, uncapped
get {"path": "gripe/get", "id": 42, "view": "summary"}  # the current-state summary, uncapped
get {"path": "gripe/get", "id": 42, "view": "comments"}  # every comment, oldest first,
                                         # paged whole (never cut mid-text)
get {"path": "gripe/get", "id": 42, "view": "full"}  # title + body + the five newest comments, no neighbours
```

The `view=` vocabulary on one gripe: `body`, `summary`, `comments`,
`full`, `fix`, plus the shared ref views `links`, `dependants`, `log`,
`raw`, `meta`, `history`, `diff`, `retired`; `default`/`abstract`/
`tags`/`status`/`detail` fold to the card, the body or `full` with an
`interpreted:` line. The cohort lists are `id=` spellings, not view
names — `id='/open'` (the live queue), `'/wontfix'`, `'/done'`,
`'/parked'`, `'/held'`, `'/holds'`, `'/queue'`, `'/batch'`, `'/stats'`,
`'/match'`, `'/recent'`; a list name passed as `view=` on a no-id get
(or beside the same `id='/<name>'`) reads as that `id='/<name>'` call
with an `interpreted:` line; on a concrete id it refuses. A kind name
(`view='alert'`) names a kind, not a view: search that kind for its own id. The hint
to search first applies only to a kind with a live search here; a
get-only kind (`calc`) names its own get, and a kind this build did not
load is reported unavailable, not pointed at a dead search.
`view='count'` on a get redirects to `search {"t": "gripe", "view": "count"}`; `view='flow'` beside a concrete gripe id redirects the
same way — a `/<list>` id is already the listing and refuses `view=`
(`id='/open', view='flow'` → "list id '/open' takes no view=" —
`/stats`, `/recent` and the rest refuse the same way). An id-less
`get {"path": "gripe/get", "view": "flow"}` is served directly — the dispatcher
answers it as the flow view.

A missing comment number reports the count and supplies a working
`next=` call. With zero comments, it opens the full read. With contiguous
numbers, it reports the valid span and opens the highest numbered comment.
With gaps, it lists existing numbers up to the display limit and opens
the paged `view='comments'` without a selector. Follow `next=` to read
the available comments.

A bare `get` shows the body (clipped at ~1500 chars when long) plus a
one-line gist of the newest comment; the full
comment timeline stays behind `view='comments'` (gr514351, gr515189). A
gripe inside a builder wave also shows a `fix:` line — batch, derived
queue, `session@host`, tree, the newest brief/handoff/review and the
landed sha — and `view='fix'` reads those texts; the loop itself is
`precis-gripe-loop-help`. The
selectors work inside `view='comments'`
or `view='full'` — and on a bare `get` a selector implies
`view='comments'`, so `get {"path": "gripe/get", "id": 42, "comments": 5}`
reads the newest five with an `interpreted:` line naming the reading:
`"comments": "<K>"` is the newest K,
`"comments": "A-B"` is comments A through B (also `'A-'`, A on),
`"comment": "<K>"` is one comment uncapped. Both views page *whole*
comments — a page that can't hold the rest names the
`"comments": "A-B"` call that reads the remainder in one fetch.
Plain `view='full'` is the bounded complete read: a long body clips
naming `view='body'`, and comments the page can't hold are elided by
ord with the windowed call named. `view='log'` remains the audit log.
## Read several gripes in one call

Batch numeric-ref reads accept up to 300 IDs with `view='list'` (handle, title and tag chips)
or `view='ids'` (bare handles). Both return one line per distinct ID in caller
order; missing, deleted or other-kind rows get a one-line status. Other batch
views keep the 50-ID cap. `view='titles'` returns each title whole, never cut like the summary or `view='list'` — use it for title-drift checks. Output pages under ~20 KB: unread ids come back as the `next:` call. `"tag_prefixes": "thread,fix"` overrides list chips.

Holding several ids, pass them at once: `get {"path": "gripe/get", "id": [42, 43, 44]}`
returns one summary block per id (tags, prio, link count, first line; up to
50); add a single-id view to map it over the batch —
`get {"path": "gripe/get", "id": [42, 43], "view": "comments"}` (or `'body'`, `'full'`,
`'links'`, `'log'`). Batch `view='body'` is one title+body section per
id — the comment timeline is not included. A batch whose joined view
would overflow the page returns the whole blocks that fit and names the
rest verbatim — `next: get {"path": "gripe/get", "id": ["<unread ids>"], "view": "full"}`
— so re-issuing that call continues where the first left off.
Batch `view='full'` blocks are whole (no body clip, no comment elision). A
whole status cohort reads the same way: `search {"t": "gripe", "status": "needs_spec", "view": "full"}` packs many gripes per page under `gripes
1-7 of 88`; follow `next: search {"t": "gripe", "status": "needs_spec", "view": "full", "args": {"offset": 7}}` until `complete`. Substitute `tags=[...]` for `status=` to export a
tagged cohort. Use `view='body'` for bodies and tags alone. A gripe too large for a
page appears alone. If it exceeds the result cap, follow the exact
`get` call in its cut note (it carries `"block_offset": "<N>"`) to finish that
gripe, then use the original page's `next:` to resume the remaining gripes.
`"comments": "rulings"` keeps only `Reto <date>:`, Ruling,
`needs-spec:`, `spec:` and `resolved:` comments and says how many it hid.
`view='index'` is accepted and equals the default listing; use `view='count'` /
`'meta'` for aggregates.
<!-- write -->
`create {"path": "gripe/tag", "id": [42, 43], "add": ["<tag>"]}` applies one edit to all of them in
a single transaction.
<!-- /write -->

A gripe's text routinely quotes the rows it is about by their
universal handles — `pa509706` a paper, `pc5155615` one paper *chunk*,
`jo512227` a job, `mx1118` a measure, `tn511707` a taxon. The title
card lists them on a `refs in text:` line. Each resolves with
`get {"path": "paper/get", "id": "pa509706"}`, the path's kind being the one the handle's
two-letter code names (a call with no path is refused with that call spelled out): a chunk handle returns that
chunk's text; a record handle opens its record — `jo<N>` opens the
job card (status, `wall_s`, and the `job_summary` chunk holding the
run's counters, e.g. `proposals=`/`dropped=`). A path whose
kind disagrees with the handle's code is refused with the call for the
handle's own kind named as the fix. Chunk handles of the numeric kinds (`gc<N>`,
`jc<N>`, …) have no chunk-level read — `get {"path": "job/get", "id": "jc<N>"}` reads the
owning ref instead, whose views list the chunks.

## Add context to an existing gripe
## Comment on a gripe
## Reply to a gripe thread {write}

```python
create {"path": "gripe/put", "id": 42, "text": "only triggers when the slug has a hyphen"}
```

Putting to an *existing* gripe appends a `gripe_comment` chunk —
same verb as create, the `id` presence routes it to append.
There is no separate `comment=` field. A comment is part of the gripe's
record (the workflow reads its comments), so it is never deleted or hidden,
yours included: correct a stale one with a new comment that says what was
wrong, e.g. `create {"path": "gripe/put", "id": 42, "text": "correction: it also triggers without a hyphen"}`.

A comment can carry an edge and tag edits in the same call, in one
transaction (a bad target, `rel=` or tag writes nothing): closing a
duplicate is one call,
`create {"path": "gripe/put", "id": 42, "text": "resolved: wontfix — dup of gr7", "link": "gripe:7", "rel": "superseded-by", "tags": ["STATUS:wontfix"]}`.
Tag edits on an append run the same `gripe/tag` validation —
`STATUS:` is closed-prefix, so removing a `STATUS:` tag without a
replacement is refused. `prio=` still belongs on `gripe/tag`.
With no `text=`, `create {"path": "gripe/put", "id": 42, "link": "gripe:7"}` (or `tags=`)
runs as the `gripe/link`/`gripe/tag` call alone, and the reply's first line says
so (`interpreted: … read as gripe/link …`). `view='full'` is the complete
read (body + every comment), and `PRIO:medium` is read as `PRIO:normal`,
also announced.
Priority is `prio` 1..10, **lower = hotter**, on a gripe exactly as on a
todo — every value is accepted. `urgent`/`high`/`normal`/`low` are aliases
for 1/3/5/8. A numeric `PRIO:3` is the same axis spelled as the column
number — `PRIO:3` writes `prio=3`; `prio=3` on `gripe/tag` is the kwarg form.

Answering a `reto:ask`: when Reto's question is fully resolved, write
the answer and drop the ask together —
`create {"path": "gripe/put", "id": 42, "text": "Reto 2026-11-11: do X"}`, then
`create {"path": "gripe/tag", "id": 42, "add": ["STATUS:triaged"], "remove": ["reto:ask"]}`.
A stale `reto:ask` inflates his decision queue. The tag drops
automatically when a `Reto <date>:` ruling comment lands or the
gripe leaves `needs_spec`; the triage tick sheds a `reto:ask` older
than its ruling — comment or body line alike — and never re-asks
the settled question, while an ask posed after the ruling stands
(gr633601, td652983). Answering on the linked ask todo settles it
the same way: an `answer: …` comment or body line there (with the
todo closed) is read as the ruling — the tick clears `reto:ask` from
the gripe even when no `Reto <date>:` line ever reaches its chunks,
and a duplicate ask or re-stamped tag afterwards is a stale marker,
not a fresh question (td776546). Only new question content — a
`needs-spec:` park or a `recommend:` with different text — re-opens a
settled gripe; the tick's own `recommend: PRIO:<n>` priority nudge is
not a question and never does. A gripe already on main
(`auto_verify`) counts as settled too.

## Correct or refine an earlier comment
## Take back a comment I made {write}

Comments are append-only. Don't try to edit; append a follow-up:

```python
create {"path": "gripe/put", "id": 42, "text": "retracting my earlier note — trigger is the hyphen, not the underscore"}
```

## Record a pipeline-stage finding on a gripe {write}
## Append a triage/test/code ledger entry {write}
## Read or rebuild a gripe's current-state summary

```python
create {"path": "gripe/put", "id": 42, "text": "suspected root cause: an12", "stage": "triage"}
```

`"stage": "<slug>"` marks the comment as a pipeline-stage
ledger entry (`triage`, `test`, `code`, … — lowercase letters, digits,
`.`, `_`, `-`). It needs `text=` and an existing `id=` — a new filing
has no ledger. After the entry commits, the put rewrites the gripe's
**summary**: the one mutable block on top of the append-only ledger,
recording which comment it was rebuilt through (the card marks it
`STALE` once newer entries exist). Dead ends survive in it as one line
each — `ruled out: X, see entry N` — so the next agent doesn't
re-investigate. Each claim appears once, under the label the newest
ledger entry mentioning it carries — scoped to the claim: the entry's
label must head that claim's own text (`recommend: retry` labels
`retry`; `recommend: replace coil` with `retry failed` in the body is
a verdict, not a `recommend:` for `retry`), and a mention under no
claim label (a later `test: X failed`) keeps `ruled out:` rather than
resurrecting the `recommend:`. A claim several entries repeat cites
them all — `see entries 1, 3`. Code locations in entries and the summary are
code-anchor handles (`an<N>`) only, never paths or snippets — a
stage `gripe/put` whose text still names a raw `path`/`path::qual` refuses:
mint the handle first, then write the entry naming it. The
pipeline's own writers maintain the same contract: the triage tick
stamps `stage='triage'` and mints `an<N>` handles for the code
locations its verdict prose names (a path or `path::qual` in the
suspected cause or recommendation lands as a handle), and the
fixer's write-back `stage='code'` — minting `an<N>` handles for the
build's touched files and changed symbols before the entry lands,
and for any path the outcome prose itself carried —
each followed by the rebuild. A
stage's fold walks the new entries one at a time and `through` only
advances past an entry the model saw whole.

Mint an exact observation with
`create {"path": "python/put", "mode": "anchor", "id": "<repo>/<file.py>~L12-L14"}`.
Read it with `get {"path": "python/get", "id": "an<N>", "view": "meta"}`. Pipeline
writers that have only a path or symbol can still issue provisional
aliases. Python reads return their recorded location as unverified.
`id='/match'` uses location text from both records to rank ledger cites.

If the rebuild fails the entry still stands — the ack names the retry:

```python
create {"path": "gripe/edit", "id": 42, "mode": "summary"}  # rebuild from the ledger
create {"path": "gripe/edit", "id": 42, "mode": "summary", "summary": "<vetted text>"}
create {"path": "gripe/edit", "id": 42, "mode": "summary", "summary": ""}  # clear
```

A hard gate runs either way: every `an<N>`/`co<N>` anchor and every
`entry N` pointer in the summary must exist in the ledger — an invented
one refuses naming it — and a raw `path`/`path::qual` refuses outright
(the summary carries handles only; mint with the `alias` put first).
`"through": "<N>"` pins the coverage point on
a manual write. `get {"path": "gripe/get", "id": 42, "view": "summary"}` reads the
block uncapped.

## A stack trace fails — which gripe owns it?
## Match an integration failure to a gripe

```python
get {"path": "gripe/get", "id": "/match", "trace": "<the stack trace>"}
```

Ranks open gripes by which of the trace's file/symbol tokens their
comment ledgers already name — literal text plus each `an<N>`/`co<N>`
handle's resolved location, all matched case-folded (`an1 ⇄
src/App.tsx` still hits `File "src/App.tsx"`) — most hits first. Each row's `last files
entry` is the newest *touched-files* entry's own file list — an entry
carries a line opening with the literal `touched files:` marker (the
fixer's write-back writes `touched files: an<N>, …`, minting the
handles first), and only that line's payload supplies the list — the
payload shares the marker's line, so a file named on the NEXT line
counts as a hit but never ownership. The newest marker's payload
decides even when it resolves to nothing (`(none resolved)` — an
older entry's files never fill back in). A later triage or test entry
naming a file adds hits but never replaces it: which files belong to
that gripe. Closed gripes don't rank. No hits means file a new one.

## Triage a gripe — I've reviewed it and it's real {write}
## Mark a gripe ready for someone to fix {write}

```python
create {"path": "gripe/tag", "id": 42, "add": ["STATUS:triaged"]}
```

`STATUS:triaged` means confirmed and ready to pick: sessions pick from
it, and the factory takes the ones that also carry a `fix:<class>` tag.
A real gripe that cannot be acted on yet is not `triaged`: park it with
a wake condition (`STATUS:parked`) or send it to `STATUS:needs_spec`.
`STATUS:` is closed-prefix and replaces atomically.

## Say a tree is working the gripe {write}

When a session starts work on a gripe it comments the tree doing the
work, and the comment states the tree's coverage:

```python
create {"path": "gripe/put", "id": 42, "text": "in progress fix-gripe-42 — covers all asks"}
# or partial: "in progress small-feat — covers the enrich_ref ask only"
```

`covers all asks` when the tree takes the whole gripe; otherwise name
which asks it covers. A bare `in progress <tree>` makes the next reader
diff the branch to learn the coverage (gr514899).

## Who fixes a gripe?
## Can I hand a gripe off to an LLM to fix? {write}

Filing is all the filer does. A triaged gripe is fixed by one of three
routes, and its tags decide which.

**A memory gripe** (`project:memory`) belongs to the gardener under
[[precis-fix-memory-gripe-help]]; it never goes to a coder.

**The factory** builds code fixes. Where its intake runs, it takes a gripe in a
dispatchable status (`open`, `triaged` or `ready_for_fix`) that carries a
fix class (`fix:code`,
`fix:skill`, `fix:docs`, `fix:web`, `fix:mcp`) and no hold tag, mints a
plan and leaves a `dispatch:` comment naming the plan root
([[precis-work-help]] § "How does a gripe reach a build lane by
itself?"). A `blocked-by` link — to a todo or another gripe — sequences
the gripe (gr656970): while the blocker is open the intake skips the
gripe, and it becomes dispatchable once the blocker reaches a terminal
STATUS; a blocker linked after the chain minted still holds its queued
build at claim. The work board row names the blocker as
`after <handle>`. To
send one gripe yourself:

```python
create {"path": "todo/put", "mode": "plan", "template": "gripe-fix", "gripe_id": 42}
```

[[precis-factory-submit-help]] has the recipe and how to read the
outcome. `hold:no-dispatch` keeps a gripe out of the intake. A hold
needs its why and its until-when: `create {"path": "gripe/tag", "id": 42, "add": ["hold:no-dispatch"], "reason": "<why, by whom, review by YYYY-MM-DD>"}`.
Without `reason=`, without a `YYYY-MM-DD` review date in it, or with a
bare deadline and no why, the tag is refused, and
`create {"path": "gripe/put", "tags": ["hold:no-dispatch"]}` at filing is refused too (file first,
then hold). Holds older than 14 days list oldest first, with reason,
review date and setter, on `get {"path": "gripe/get", "id": "/open"}` page one, in
the work view and at `get {"path": "gripe/get", "id": "/holds"}` (paged with
`page` / `page_size`; an over-budget page prints an
`"offset": "<N>"` continuation naming the first unshown row; `sort`
and closure bounds are refused there).

**A session already working in that code** fixes it in its own tree:
claim it (`create {"path": "gripe/tag", "id": 42, "add": ["claimed-by:<you>"]}` moves it
to `fixing`), comment the tree and its coverage (above), and end the
squash subject with `(gr42)`. Landing writes the `resolved:` comment and
`STATUS:auto_verify`.

A coordinator's manual builder wave is [[precis-gripe-loop-help]]. The
`fix_gripe` job is switched off; [[precis-fix-gripe-help]] is its
reference page.

## Show me what is working this gripe

```python
get {"path": "gripe/get", "id": 42}  # status, claim, dispatch: and in-progress comments
search {"t": "todo", "link": "gripe:42"}  # the plan or code todo fixing it
```

## Mark a gripe as won't-fix
## Decided not to fix this bug {write}

```python
create {"path": "gripe/put", "id": 42, "text": "resolved: wontfix — root cause is upstream in marker; tracking there instead", "tags": ["STATUS:wontfix"]}
```

One call — the comment and the status flip land in the same
transaction. A terminal or verify `STATUS:` needs the comment text itself
to start `resolved:`. `wontfix` is a kept final
state — it doesn't imply deletion. Use `gripe/delete` separately when
you want the gripe gone from search.

## Defer a gripe without fixing or closing it
## Park a gripe {write}

Park it with a wake condition, which takes it off every open queue until
the condition is met ("Park a gripe until something happens" above lists
the condition types):

```python
create {"path": "gripe/put", "id": 42, "tags": ["STATUS:parked"], "until": "the F20 freeze is over"}
```

## Close a gripe after the fix is merged
## Retire a gripe that's been resolved {write}

```python
create {"path": "gripe/put", "id": 42, "text": "resolved: <sha> (r<N>) — <how verified>", "tags": ["STATUS:done"]}
```

One call — comment and close land together (two calls,
`create {"path": "gripe/tag", "id": 42, "add": ["STATUS:done"]}` after the put, work
too). `STATUS:done` and `STATUS:wontfix` are refused unless the gripe's
newest comment starts `resolved:`. Won't-do is
`resolved: wontfix — <reason>` plus `STATUS:wontfix`. `gripe/delete` is only for
duplicates, spam and gripes filed in error; a soft-deleted gripe still
`get`s read-only (title, last STATUS, last comment).

`STATUS:verify` / `STATUS:auto_verify` also need that newest comment.
If a tag call refuses, record the actual resolution first, then tag:

```python
create {"path": "gripe/put", "id": 42, "text": "resolved: <sha> (main, release pending) — <how verified>"}
create {"path": "gripe/tag", "id": 42, "add": ["STATUS:auto_verify"]}
```

A gripe-loop mirror still starts `work:`, never `resolved:`. It is progress,
not resolution evidence; the loop's landing/verification writer owns closure
(`precis-gripe-loop-help`).

Near-miss status spellings with one reading run as canonical and say so
(`'STATUS:closed'`/`'resolved'`/`'fixed'`/`'landed'` read as
`STATUS:done`); anything ambiguous still refuses with the valid list.

## Bundled into a planned-work spec

A gripe folded into a planned-work spec stays `STATUS:triaged`; record
the home in a comment ("home is <spec name>"). Separate homed from
not-yet-homed:
`search {"t": "gripe", "status": "triaged", "q": "home is"}`.

## Soft-delete a duplicate I filed by mistake {write}

```python
create {"path": "gripe/put", "id": 42, "text": "duplicate of gripe:38"}
destroy {"path": "gripe/delete", "id": 42}
```

## Who filed this gripe?
## Was this filed by a human or an agent?

New writable filings carry server-owned `meta.filed_by`: the available
client, session, actor, producing source and agentlog id. Inspect it with
`get {"path": "gripe/get", "id": "<N>", "view": "raw"}`. Callers cannot supply this metadata.
The `/gripes/N` page shows the origin beside the filing time, with a short
session prefix (full id on hover), plus the trust origin and confidence.
Model stays **unknown** unless recorded by an agentlog or declared by the
client; a client declaration is labelled **declared**, never inferred from
the client name. An agentlog may resolve the model after filing.

Read-only filings still use `file_gripe_readonly(text, text)` without this
stamp: their `agent:<run>` and `source:agent_ro` tags appear on the page
instead. Older rows may have neither stamp nor tags. The `/gripes` web
form also keeps its signed-in `user:<login>` tag and body attribution.

## Which gripes do workers file automatically?

Three automated filers exist. The daily `call_errors` pass files gripes
for clusters of MCP calls the server rejected before real work, tagged
`origin:call-errors` + `callerr:<mcp|skill|hint|needs-triage>`; repeats
bump the open gripe with a count comment instead of re-filing. The
weekly `call_patterns` pass mines the trailing 7 days of the whole
dispatch ledger for misuse, post-error help-seeking, retry-to-success
and abandon patterns, tagged `origin:call-patterns` +
`origin-class:self-improvement`. A pattern already on file (dedup by
detector+kind+error-head fingerprint) bumps its gripe with a comment
instead of re-filing; at most 5 new gripes file per run, and each run
also writes a one-paragraph digest memory (the week's counts, cap and
below-threshold leftovers) tagged `origin:call-patterns`. The health
digest router files `origin:health-digest-router` gripes for watchdog
alerts past their self-heal budget. None of the three sets a PRIO (the
column is human-only, gr604593); each carries the auto-filing score
(2.0, a critical alert 16) so judged gripes sort first. `call_errors`
and the router close their own gripe when the condition clears
(call_errors: no matching error for three daily passes) with a
`resolved: auto-closed: …` comment and `STATUS:done`. `call_patterns`
never closes: a pattern that stops recurring just stops being bumped,
so close its gripe yourself once the underlying friction is fixed.

A `gripe_triage` tick fires every 15 minutes, off on a host unless its
resolved `gripe_triage` service_config prio is > 0 (an exact-host row
beats `*`, so a `prio 0` host skips even under a fleet-wide light). It leases up to 40 oldest
`STATUS:open` gripes (`reopened` first) once the parents pass has run
(or the row is an hour old), makes one Sonnet-class batch call, and
writes `fix:<type>` (repository fixes — CI, deploy, scripts, hooks,
tests, workers — are `fix:code`; `infra` is no longer offered), `cluster:<slug>`, `size:S|M|L`, a computed PRIO
and `STATUS:triaged`. It can also CLOSE: a `fixed` verdict backed by a
commit citing the gripe writes `STATUS:done` when the commit is
provably deployed (ancestor of `origin/prod`, or listed in the
deploy-time `deployed_history.txt` the redeploy lands in the worker
venv's `share/precis/` — trusted only while its `# sha` header
matches the installed commit;
cite fixes as `type(scope): subject (gr<id>)` or a `fixes gr<id>`
body line; a `Refs gr<id>` mention does not count, and a `docs(`
subject never counts) and `STATUS:verify` when it is
on main only. `noise`, `not-a-bug` and `working-as-designed` verdicts
write `STATUS:wontfix` with the reason. Holds: a closing verdict
needs a reason; a reopened gripe is never closed (no `fixed`, `noise`
or dispute close);
an owner-filed gripe's dispute stays `triaged` + `disagreement` for
the owner's ruling; dispute closes cap at 5 per tick, the overflow
held the same way. Duplicates are decided at triage (gr823759): a
`same root cause` judgment MERGES — the gripe closes `wontfix`
(`resolved: duplicate of gr<N> — why`), the parent keeper gets a
`supersedes` link to it and a `merged:` comment carrying its facts, including earlier merges; a
`different cause` judgment keeps both, linked `related-to` with the
one-line reason; an owner-filed or reopened gripe's duplicate judgment
stays a suggestion (`dup-suggest:` comment + `meta.dup_suggested`) for
a human to confirm. `fix:reto` gripes get tagged
`reto:ask` — each flagged gripe files its own `ask-user` todo on the
asks list, `meta.ask` carrying the question, 2-4 priced options and
the recommended one marked.
It never edits the gripe body.

## Link a gripe to a related paper or chunk {write}

```python
create {"path": "gripe/link", "id": 42, "target": "pa5", "rel": "related-to"}
create {"path": "gripe/link", "id": 42, "target": "gripe:38", "rel": "supersedes"}
```

The supersession/related graph shows up in the `Links:` section of
`get {"path": "gripe/get", "id": "<N>"}`, so a reader sees the relationship without
prose spelunking — but only if you actually make the link. A prose
pointer ("supersedes gr38") in a comment is invisible to the graph;
planner and search can't traverse it.

## Split a big gripe into focused children
## Break one broad complaint into several actionable ones
## Supersede a vague gripe with sharper ones {write}

A sprawling gripe ("embedders keep dying") is hard to fix as one
unit. Split it into focused children and record the relationship as a
**link**, not prose — do it at creation so the step never gets skipped:

```python
# child carries the supersedes link from birth
create {"path": "gripe/put", "text": "embedder health signals lie — nothing can auto-heal a wedged embedder", "link": "gripe:50906", "rel": "supersedes"}
create {"path": "gripe/put", "text": "decouple the GPU-node embedder from the compute GPU", "link": "gripe:50906", "rel": "supersedes"}

# then park (or wontfix / delete) the broad parent
create {"path": "gripe/put", "id": 50906, "text": "split into gr51394 (health signals) + gr51395 (GPU contention)"}
create {"path": "gripe/tag", "id": 50906, "add": ["STATUS:wontfix"]}  # kept on record, superseded
```

Use `rel='supersedes'` when the child *replaces* the parent's scope,
`rel='related-to'` when it's merely adjacent. Retire the parent
(`gripe/delete`) only once every live thread it carried is linked out —
otherwise you lose the trail.

## Tag the repo a gripe is about {write}

`repo:<name>` (fix-tree targeting) and `project:<slug>` (which project
the gripe is *against*, above) are different axes — `repo:` tells a
`fix_gripe` job which tree to clone, `project:` is the triage axis the
census groups by.

If you've got more than one project under the same precis
instance, tag the gripe with the repo name so `fix_gripe` knows
which tree to clone:

```python
create {"path": "gripe/put", "text": "auth handler chokes on empty cookies", "tags": ["repo:my-other-project"]}
# or after the fact:
create {"path": "gripe/tag", "id": 42, "add": ["repo:my-other-project"]}
```

Filter by repo when triaging:

```python
search {"t": "gripe", "tags": ["repo:my-other-project", "STATUS:open"]}
```

Gripes with no `repo:` tag fall back to the deployment's
`PRECIS_FIX_REPO_DIR` (the single-repo workflow). The set of
allowed repo names is deployment-side
(`PRECIS_FIX_REPOS` JSON map); submitting a fix_gripe job for an
unknown repo is rejected at the `job/put` call.

## Gripe vs todo vs memory

| Capture                                  | Use      |
|------------------------------------------|----------|
| "This annoyed me, don't know why yet"    | `gripe`  |
| "I will do this"                         | `todo`   |
| "Here's a thought I want to keep"        | `memory` |

Gripe is pre-articulation friction. Memory confusion gets a
`project:memory` gripe even when you have evidence for the repair. For
other work, if you already know the fix, skip straight to `todo`.
If you understand why something matters
and want it findable, use `memory`.

## A memory complaint is a plain gripe

Noticed a memory that is stale, thin, ungrounded, in the wrong hub, too
big or contradicted? Do not fix it on the spot and do not drop it. File
one string and move on, as a fix marker: the memory handle, then what is
wrong with it in parentheses:

```python
create {"path": "gripe/put", "text": "fix: me123 (still says CSV export; the code writes JSON)"}
```

No tag, relation or Goal/Route block is needed for this quick form. The
triage tick classifies it, tags `project:memory`, links the memory with
`raises-concern-about`, and the gardener fixes or declines it first on its
next pass, closing it with a `resolved:` comment. Until then the
gripe retains the review request and evidence. Use the full form below for route disagreements.

The gardener reviews only the memories a marker line names:
`fix: me<N> (<what is wrong>)` on a line of its own, in the gripe body or
in any later comment. The parenthesised reason is required and becomes
the review's title. One gripe may carry several markers, one per line,
and each memory gets its own review; a marker added in a later comment
is picked up on the gardener's next pass. A memory handle that only
appears in prose is context and starts no review, in the body or in a
comment. When triage routes a gripe to the gardener and finds no marker
line for the memory, it comments once on the gripe with the line to add.
`fix: gr<N> (…)` and `fix: td<N> (…)` are read the same way but
start no memory review. This text marker is separate from the
`fix:<class>` tags and from the `fix:` line of a builder-wave `get`.

A gripe that asks to change the repo and merely names a memory as the
source — "skill X lacks the fact me123 holds" — is a repo fix
(`fix:docs`/`fix:code`/…), not a memory complaint: the tick keeps it in
the repo lane so a builder can land it. `project:memory` is only for
gripes asking to change the memory node itself.

## Tool bugs and memory confusion go to gripes

A gripe reports something wrong with the **precis tool / MCP surface /
repo** — a verb that errors, a misleading message, a missing affordance,
a handler bug. It is fixed by the session owning the relevant thread, in *this codebase*.
Memory confusion is the content exception: file `project:memory` with the
goal, routes and claims; the gardener owns its repair.

A defect in **content you are authoring or auditing** — a draft chunk
with a missing `\citep{}`, an empty section stub, an unsupported claim, a
table with no backing data — is **not** a gripe. Filing it as one dumps
manuscript work into the code bug-tracker, where no one will
act on it. Route it to the content substrate instead:

| You found…                                              | File as |
|---------------------------------------------------------|---------|
| a precis verb/handler/message bug                       | `gripe` |
| wonky, inconsistent or unclear memories                 | `gripe`, `project:memory` |
| a draft chunk that needs work (add cite, fill stub)     | `todo`, linked to the draft chunk |
| evidence that a claim *is* supported by a source chunk  | `finding` (`cited_in=` the source) |

Rule of thumb: if the body leads with a draft/paper chunk handle
(`dc…` / `pc…`) and describes a manuscript problem, it belongs on a
`todo` (or `finding`) anchored to that chunk — never a `gripe`. A
citation audit emits findings and todos, not gripes.

## How fast are gripes burning down?
## Pipeline questions — cohort counts, facets, flow

```python
search {"t": "gripe", "view": "count", "group_by": "state"}  # cohorts now
search {"t": "gripe", "view": "count", "status": "*", "group_by": "tag:area"}                           # by theme
search {"t": "gripe", "view": "flow", "since": "7d"}                   # opens/closes per day
search {"t": "gripe", "status": "done", "closed_since": "2026-11-01", "closed_until": "2026-11-08"}                     # closed in [A,B)
search {"t": "gripe", "view": "count", "status": "done", "group_by": "tag:thread", "closed_since": "2026-11-01"}                    # closings per thread
search {"t": "gripe", "view": "count", "status": "done", "group_by": "tag:goal", "closed_since": "2026-11-01", "closed_until": "2026-11-08"}                    # fixed, by goal
```

`view='count'` + `group_by` (`state`, `meta.<key>`, `tag:<axis>`)
is the **snapshot** — "which cohorts are busy right now" — and
`since=`/`until=` bound the counted set by mint time. The
`closed_since`/`closed_until` pair bounds **closure** time instead —
the STATUS tag's set-time — on a queryless listing (newest-closed
first) or `view='count'`; `status='resolved'` reads as `done`, and
`get {"path": "gripe/get", "id": "/done"}` pages the same newest-closed list.
`view='flow'` is the **trend** — opened vs closed per bucket
(`"bucket": "<hour|day|week|month>"`), net, and
median/p90 open-to-close time read off the STATUS tag's set-times,
plus a live `open now` count. Together they answer "is the backlog
draining" and "which lanes are busy" without leaving the MCP — the
full vocabulary is in `precis-search-help`'s count/flow sections.

## Lifecycle reference

`get {"path": "gripe/get", "id": "/stats"}` shows cumulative progress over the last
1, 6, 12 and 24 hours, also displayed on the gripes web page. Fixed counts
live gripes done or awaiting verification, timed by the current STATUS tag.
Verified counts done gripes with a success comment written with that closure.
Reopening removes a gripe from both counts. Closed as dup counts gripe
successor closures — a live `STATUS:wontfix` close timed by that STATUS
attachment, or a retirement timed by `retired_at`. These are
current-cohort counts, independent of list
filters; `/stats` takes neither `q=` nor a detail `view=`.
Its last line is the friction lane's lifetime measure (gr764123):
reports filed, groups released, groups aged out, and the junk rate
(aged out ÷ filed) — the one-query check on the holding lane above.

| Tag                    | Meaning                                 |
|------------------------|-----------------------------------------|
| `STATUS:open`          | Just filed, untriaged                   |
| `STATUS:triaged`       | Real; the pick list — claim one and fix it |
| `STATUS:fixing`        | Claimed: `create {"path": "gripe/tag", "id": "<N>", "add": ["claimed-by:<you>"]}` writes it (4 h CAS lease, as on todos); dropping the lease without a `resolved:` comment returns it to `triaged` |
| `STATUS:ready_for_fix` | Legacy (review-before-merge); new writes use `triaged` |
| `STATUS:in_review`     | Legacy (review-before-merge); new writes use `auto_verify` |
| `STATUS:verify`        | Legacy spelling of `auto_verify` (pre-split rows); still accepted |
| `STATUS:auto_verify`   | On main, waiting for a gated release: needs a newest `resolved: <sha> (main, release pending)` comment (`scripts/ship` writes both for every `grN` ending the squash subject; skipped while a factory build is open, gr686283); releases the lease. `scripts/gripe-validate` / the `gripe_validate` job flips it to `done` once the sha is on prod — or back to `triaged` when the release gate is red; a `live-when:<service>` tag holds it at verify while no `service_config` row lights that service anywhere. The triage worker also parks deployed-pending fixes here (`fix-sha:`) |
| `STATUS:user_verify`   | Same wait, but a human must check the fix (the lander opts the gripe in at ship time). Each deploy keeps ONE ask-user todo listing the cohort; the gripes close when it's answered |
| `STATUS:needs_spec`    | Ill-specified (size L or `fix: spec`, no `spec:` line in the thread) — parked until a graph spec names it (the deploy verifier closes it then) or a human sends it back to `open` ("move back to new" on the web detail page — writes a comment) |
| `STATUS:parked`        | Waiting on a `meta.until` wake condition (gr/td ref done, sha in prod, a date, or free text) — off every open queue; the `gripe_parked` pass returns it to `open` when met. Requires `until` on the parking call |
| `STATUS:held`          | A friction filing held for the `gripe_triage` grouping lane (gr764123) — off every open queue like `parked`, but machine-managed: no `until`, never set by hand. The sweep releases its group to `open` on reports from 3 separate runs inside 30 days, else closes it `wontfix` |
| `STATUS:done`          | Fixed/resolved — terminal; hidden from the live queue |
| `STATUS:wontfix`       | Decided not to act (kept on record)     |
| (deleted)              | `gripe/delete` — duplicates, spam and gripes filed in error only. A *fixed* gripe is a `resolved: <sha> (r<N>) — <how verified>` comment + `STATUS:done` |

## An answered ask sheds its reto:ask tag

Once the question is ruled on and the
gripe carries the answer, remove `reto:ask` in that same write (a
`Reto <date>:` ruling — comment or body line — or a move off
`needs_spec` drops it for you; a ruling newer than the ask also
suppresses triage's own re-ask of that question). An `answer:` on
the linked ask todo counts as the ruling with or without the tag
drop — the tick reads it and clears `reto:ask` itself (td776546).

## When precis stops responding
## A put timed out — did it land?

A stalled `gripe/put` may have committed anyway, so don't blind-retry it —
that risks double-filing. While precis is down your only moves are to
restore the connection or wait about five minutes — don't carry on
without it (the MCP-down rule — [[mcp-down]]). For the writes that
never confirmed:

1. Keep a short list (verb, kind, first line, when).
2. When precis is back, `search` for each one to see whether it landed.
3. Re-file only the missing ones — reusing the write's original
   `idem_key=` if it carried one, else a fresh `<session>:<serial>`
   (e.g. `outage-2026-11-13:2`). The key dedupes only writes that
   carried it — a fresh key cannot merge onto an earlier write, keyed
   or not; the search above is what catches an unkeyed original. What
   it buys you: if the re-file itself stalls, its own retry is safe.
   See `precis-put-help`, "Make a retry safe with idem_key".
4. Clear the list, then file **one** gripe about the outage itself —
   what you were doing, how long it lasted, which writes were affected.

If you find a write half-landed (a ref you can now see), don't re-file;
link or comment the recovery note onto the surviving ref instead.

## See also

- [[precis-fix-memory-gripe-help]] — replay and resolve a `project:memory` complaint
- [[precis-gripe-loop-help]] — the builder-wave loop: batch, brief, assign, handoff, verdict, land, close
- [[precis-fix-gripe-help]] — reading existing `fix_gripe` jobs (lane OFF)
- [[precis-job-help]] — monitor/cancel fix attempts
- [[precis-search-help]] — search across kinds
- [[precis-todo-help]] — promote a gripe to a todo

## Origin classification

Filings and triage infer the open tag `origin-class:human`,
`origin-class:self-improvement` or `origin-class:specification` from explicit
filing tags, then the first line. Known human writer context also counts.
Unknown provenance stays untagged. An existing origin-class tag is preserved;
use `gripe/tag` to remove the old value and add a corrected one.

Filter with `search {"t": "gripe", "tags": ["origin-class:human"]}`;
count with `search {"t": "gripe", "view": "count", "group_by": "tag:origin-class"}`.

`precis gripe origin-backfill --status done` reports counts and unclassified
handles without writes. Review the report, then pass `--apply` to stamp
classifiable rows. Existing classifications remain untouched.

## Goal axis

The open tag `goal:<value>` records what campaign the gripe serves:
`reaction-graph` | `pathway` | `pcb` | `memory-graph` | `work-model` |
`search-surface` | `llm-router` | `other`. The triage tick stamps it from
the gripe's `thread:`/`cluster:` tags (ordered glob map — thread rules
first); a hand-set `goal:` is never overwritten.

Fixed-per-goal read:
`search {"t": "gripe", "view": "count", "status": "done", "group_by": "tag:goal", "closed_since": "<A>", "closed_until": "<B>"}`.

`precis gripe origin-backfill --goal` runs the same stamp as a backfill —
dry-run by default, `--apply` writes. Existing `goal:` tags stay untouched.
