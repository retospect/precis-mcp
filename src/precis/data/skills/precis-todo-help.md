---
id: precis-todo-help
family: work
title: precis — create, prioritise, complete todos
summary: basic todo CRUD — create, prioritise, complete; status workflow, project and topic tagging
answers:
  - how do I file something I need to do?
  - how do I see what's on my plate?
  - how do I mark a todo as done?
  - how do I set the priority on a task?
  - how do I tag a todo with a project or topic?
applies-to: todo/get, todo/put, todo/edit, todo/delete, todo/tag, todo/link, search
status: active
tags: verbs, workflow
kinds: todo
---

# precis-todo-help — create, prioritise, complete todos

Todos are work items in the store. The canonical address is the
**handle** `td<id>` (e.g. `td122`) — copy it from search/get output.

## Create a todo
## Add a new task to my queue
## How do I file something I need to do?

Follow [[precis-notation-canon]] §“Dates and source lines” when writing todo prose.

```python
create {"path": "todo/put", "text": "Review section 3 of abazari2024design."}
create {"path": "todo/put", "text": "Draft the abstract.", "prio": 3}
create {"path": "todo/put", "text": "Wait on reviewer feedback.", "tags": ["project:precis-v2"]}
```

Server assigns the integer id and defaults to `STATUS:open`. Pass
`"prio": "<N>"` / `tags=` on `todo/put` to set priority or project in one
round-trip.

## Mint a plan from a template
## Which plan templates can I use?

`mode='plan'` mints a fixed todo subtree. Supply the template name and
its arguments as plain arguments; omit `title`, `text`, `tags`, and `link` because
the template supplies the nodes. Optional `parent_id` nests the root.

```python
create {"path": "todo/put", "mode": "plan", "template": "gripe-fix", "gripe_id": 123}
```

| Template | Required args besides `template` | Optional args |
| --- | --- | --- |
| `gripe-fix` | `gripe_id` | `lane` |
| `gripe-fix-direct` | `gripe_id` | `lane` |
| `spec-build` | `section` | `lane` |
| `hand-land` (internal; minted by `scripts/ship --factory-review`) | `title` | `summary`, `vendor`, `head` |
| `slice-tree` | `section` | — |
| `release-pass` | — | — |
| `pr-intake` (reads the PR from GitHub; refuses a PR that already has an intake plan) | `pr` | — |
| `repo-batch` | `repo`, `slices` | `glue`, `bump` |

`pr-intake` is minted automatically by PR polling; a hand call is
`create {"path": "todo/put", "mode": "plan", "template": "pr-intake", "pr": 73}`.

`gripe_id` is a numeric ID; `section` is a spec section address;
`board` identifies a PCB. `repo-batch` adopts existing slice todos for
another repository. An omitted or unknown template returns the current
names; missing required arguments return a call showing the needed keys.
See [[precis-factory-submit-help]] for factory node shapes and submission.
`precis-plan-help` covers the separate `kind='plan'` surface.

## Link a custom plan todo to a spec memory

For your own title, details, tags and spec link, omit `mode`:

```python
create {"path": "todo/put", "text": "Implement the spec", "body": "Scope and acceptance checks…", "tags": ["project:example"]}
```

This creates a plain todo with the spec edge; it does not mint a factory
subtree. For automatic execution use a template or the hand recipe in
[[precis-factory-submit-help]].

## Comment on a todo

```python
create {"path": "todo/put", "id": 122, "text": "Blocked on the dataset; ETA Friday."}
```

`text=` on an existing todo appends a comment (the gripe idiom);
`tags=`/`untags=` ride along in the same transaction — comment-then-close
is one call: `create {"path": "todo/put", "id": 122, "text": "done — pr merged", "tags": ["STATUS:done"]}`; drop tags atomically with `untags=`, e.g.
`create {"path": "todo/put", "id": 122, "text": "answered", "tags": ["STATUS:done"], "untags": ["waiting-for:reto"]}`. Tag-only changes use
`todo/tag` with `add=` / `remove=`. A list of asks takes ONE answer in one
call — `create {"path": "todo/put", "id": [122, 124, 131], "text": "answer: <the one answer>", "tags": ["STATUS:done"], "untags": ["ask-user"]}` appends the same
comment to every ask; each ask is checked on its own and a refusal (a
lane-breaker / `release-review-wait:` / `approval` ask from a worker
source) is named while the rest go through. A bare `todo/get`
shows the newest 3, older ones as one-liners — each newest comment longer
than ~2500 characters is cut mid-text (head + tail, 2000-char budget) with
a marker naming `"comment": "<K>"` for the whole one; `spec:` / `brief:`
work orders stay whole. `get {"path": "todo/get", "id": 122, "view": "comments"}` shows
all, oldest first, paged whole — and selects: `"comments": 5` the
newest 5, `"comments": "3-7"` a comment-number window,
`"comment": 4` one comment uncapped; on a bare get a selector reads
as `view='comments'`. Use numbered comment headings to choose a window.
An `"comment": "<K>"` naming a number the todo does not have never
refuses (gr819217): the response names the miss and the valid span —
the existing numbers instead when deleted comments left gaps — then
shows the card on a bare get (the newest-3 / one-liner summary above),
the whole paged timeline on an explicit `view='comments'`. A range
with no comments still refuses (gr688479), reporting the count and a
valid span when numbering is contiguous, or listing existing numbers
up to the display limit when there are gaps. Follow the working
`next=` call — on a nonempty timeline it reads the window from the
first to the last existing number; never re-issue the failing range.

The details body
reads alone via `view='body'` (title + untruncated `todo_body` — the call a
`… cut:` marker names when the whole card can't fit). The ref's `meta`
dict (workspace, llm_tier, op, …) reads via `view='meta'`.
A comment is part of the todo's record (the workflow reads briefs,
verdicts and answers from them), so it is never deleted or hidden, yours
included: correct a stale one with a new comment, e.g.
`create {"path": "todo/put", "id": 122, "text": "correction: step 2 is already done"}`.
Edit the details body in place with `create {"path": "todo/edit", "id": 122, "mode": "find-replace", "find": "old", "text": "new"}` (or `mode='insert'`).

## Why did an automatic planner stop?

Read the todo's `view='meta'`: `meta.halt` records the class, producing
job, UTC time, summary and retry-audit reason. Planner conclusions use
`halt-class: infra|blocked|misconceived|cost-cap`; the runner applies the
state. Infrastructure parks recover after cooldown, or one shared outage
probe; task-design failures get one repair attempt. Dependency parks wait
for their named dependency, and cost caps require an owner budget change.
`ask-user:uncertain-halt-outcome` requires review before repeating possible
writes. Never clear it to force an automatic retry. Missing audit also
requires review. Resolving a `breaker:infra-outage` alert releases its
audited cohort on the next dispatch pass, preserving other holds.
The nursery's `stale-halt` alert surfaces legacy or contextless terminal
halts older than 14 days for review; it never retries them automatically.
A `triage:` comment on the todo, newer than the halt, records the review
and clears the alert.

## See what's on my plate
## List my todos
## Show me the queue

```python
get {"path": "todo/get"}  # alias for /recent
get {"path": "todo/get", "id": "/recent"}  # most recent 20, any status
search {"t": "todo", "view": "active"}  # open + doing + blocked + paused (the queue)
search {"t": "todo", "view": "doing"}  # in-progress only
search {"t": "todo", "view": "blocked"}  # blocked-by links + STATUS:blocked
search {"t": "todo", "view": "done"}  # completed
search {"t": "todo", "view": "flat"}  # every live todo: id | status | parent | title (alias: 'index')
```

`get {"path": "todo/get", "id": [1, 2], "view": "titles"}` returns full titles for a batch (≤50 ids, never cut; pages under ~20 KB with the unread ids as `next:`).

(The old `id='/open'` `/queue` `/doing` `/blocked` `/done` paths still
work as deprecated aliases of these views.) `get {"path": "todo/get", "id": "<N>", "q": "…"}` is find-in-ref — the matching passages inside one todo
(`precis-get-help`). `get {"path": "todo/get", "id": "<N>", "view": "fisheye", "depth": 1}`
renders one todo plus its neighbourhood — summaries grouped as
`### Step 1 via parent`, `via child`, `via sibling` and one group per
link relation (`via blocked-by`, …) — the handoff view that needs no
full-tree walk. A plain get of one todo is this same read
(`precis-fisheye-help`).

## Start work on a todo
## Mark a todo as in-progress
## How do I move a todo to doing?

```python
create {"path": "todo/tag", "id": 122, "add": ["STATUS:doing"]}
```

`STATUS:` is closed-prefix and replaces atomically — setting a new
value removes the previous one. No separate remove needed.

## Mark a todo done
## Complete a todo
## How do I close out a finished task?

```python
create {"path": "todo/tag", "id": 122, "add": ["STATUS:done"]}
create {"path": "todo/tag", "id": 122, "add": ["STATUS:won't-do"]}  # decided not to do it
create {"path": "todo/tag", "id": [122, 123, 124], "add": ["STATUS:done"]}  # several, one transaction
create {"path": "todo/put", "id": 122, "text": "done — what landed", "tags": ["STATUS:done"]}  # comment + close, one call
```

`id=[...]` (up to 50) also works on `get {"path": "todo/get", "id": ["<id>"]}`, which
returns one summary block per id instead of the full render; a single-id
view maps over the batch (`get {"path": "todo/get", "id": [122, 123], "view": "comments"}`).

## Change priority
## Re-prioritise a todo
## Bump a todo to urgent

```python
create {"path": "todo/tag", "id": 141, "prio": 1}  # hottest — preempts the rotation
create {"path": "todo/tag", "id": 141, "prio": 8}  # cold
create {"path": "todo/tag", "id": 141, "add": ["PRIO:urgent"]}  # alias for prio=1
create {"path": "todo/tag", "id": 141, "add": ["PRIO:3"]}  # the number spelling — same axis
create {"path": "todo/put", "text": "Fix the gate.", "prio": 3}  # set at create
```

Priority is the `prio` column (1..10, **lower = hotter**, default 5) —
it drives the doable/dispatch ordering. The `PRIO:` tag form takes the
name (`urgent`→1 · `high`→3 · `normal`→5 · `low`→8) or the number
itself (`PRIO:3` → `prio=3`), translated on write and **stripped** —
priority lives in the column only, never a tag row, so don't filter by
`tags=['PRIO:...']` (nothing stores it).
Removing a `PRIO:*` tag clears the column back to the default.
Reads render the ladder name with the number — `prio: 3 (high)` on the
card; an off-ladder number shows bare (`prio: 2`).

## Block a todo on another ref
## Mark a todo as waiting on something else
## How do I say this is blocked by another todo?

```python
create {"path": "todo/tag", "id": 141, "add": ["STATUS:blocked"]}
create {"path": "todo/link", "id": 141, "target": "todo:158", "rel": "blocked-by"}
create {"path": "todo/link", "id": 141, "target": "pa5", "rel": "blocked-by"}
```

`STATUS:blocked` marks the state; `todo/link` with `rel="blocked-by"`
records what it's waiting on. Targets carry an explicit kind prefix
(`todo:158`, `paper:<slug>`, `markdown:notes/x.md`). The edge sequences
dispatch (gr656970): a todo with an open `blocked-by` target — a todo
or a gripe — is not dispatched by `plan_dispatch` until the blocker
reaches a terminal STATUS, and a `run_slice` job already queued
re-checks at claim, so a blocker linked after minting still holds the
build. The blocked todo shows on the work board row as
`after <handle>` and in `search {"t": "todo", "view": "blocked"}` naming
the blocker. The same holds in reverse: a gripe a todo is blocked on
holds the todo, and a gripe blocked by anything stays out of the
factory intake until its blocker closes (see [[precis-gripe-help]]).
A `factory-build` todo that carries a hold tag (`needs-spec`, `skip`, a
gripe hold) or an open blocker is refused at mint, not only skipped by the
survey, so clear the hold or resolve the blocker before re-offering it.

`waiting-for:reto` marks a question for Reto. Once he has ruled and the
todo carries the answer, remove the tag right after that write
(`create {"path": "todo/tag", "id": "<T>", "remove": ["waiting-for:reto"]}`) so it leaves
his decision queue. `waiting-for:coordinator` is the same shape aimed
at the fleet coordinator — rows land on
`search {"t": "todo", "view": "coordinator"}`, not the owner's asks list.
The `asks_triage` service (15-minute tick, dark unless its
`service_config` prio lights it) reads each untriaged asks row and
resolves, routes, or rewrites it before it reaches the owner; every
handled row carries an `asks-triage:<outcome>` stamp, and both list
headers report any `N untriaged` left behind. A terminal row
(`needs-terminal` / `credentials`) is kept by rule with no model call —
an action only the owner can perform is never routed away — and a
mis-routed one (routed stamp + `waiting-for:coordinator` + an
owner-only tag) is recovered back onto his list on the next tick. An
`ask-user:uncertain-halt-outcome` row is a halted lane, not a
question: the pass re-audits the prior attempt and re-arms it only
when the audit verifies (stamp `rearmed`); otherwise it parks on the
coordinator queue (`routed`) with the audit attached — unless the row
is terminal, in which case the held park stays with the owner (`kept`).
A row it routes
`chore:<kind>` folds into that kind's batch todo and parks on
`waiting-for:chore-batch` — the batch owns the work; lift the park
only as the batch drains the member, never to run the member itself.

## Move a todo under another (reparent)
## Change a todo's parent in the tree
## How do I nest one task under another?

Todos form a tree. Move an existing todo with the `parent` relation
on `todo/link`:

```python
create {"path": "todo/link", "id": 141, "target": "todo:158", "rel": "parent"}  # 141 becomes a child of 158
create {"path": "todo/link", "id": 141, "rel": "parent", "mode": "remove"}  # detach 141 to a top-level root
```

A move that would form a cycle, nest deeper than the tree's depth
cap, or touch a strategic / tactical node from a worker source is
rejected. To set the parent when *creating* a todo, pass `"parent_id": "<N>"`
on `todo/put` instead. (`"parent": "<N>"` — the rel's name — is a common
mis-spelling; it reads as `parent_id`.) The current parent shows under
`## parent` in `get {"path": "todo/get", "id": 141, "view": "links"}`.

## Rewrite a todo's text
## Edit / fix the wording of a todo
## How do I change what a todo says without losing its place?

```python
# text= changes the title.
create {"path": "todo/edit", "id": 122, "mode": "replace", "text": "Review section 3 of abazari2024design (focus on the kinetics)."}
# body= replaces the complete details; the title stays attached.
create {"path": "todo/edit", "id": 122, "mode": "replace", "body": "Compare the rate constants in Table 2."}
get {"path": "todo/get", "id": 122, "view": "log"}  # previous title/details
```

Pass either or both fields. The id, parent, links, and tags stay attached;
the previous title/details remain in the log. Title/body rewrites use
`mode='replace'`. An edge pinned on the body chunk re-homes onto the
rewrite — or drops when it would collide with an identical surviving
edge; the ack names either. Owner-only on strategic / tactical nodes
(same authority as delete / reparent).

## Fill a plan gate's sha after a hand land

```python
create {"path": "todo/edit", "id": "<gate td>", "mode": "gate", "sha": "<7-40 hex sha>", "landed_by": "td<build todo>"}
```

`mode='gate'` is the MCP door for the post-land write the factory's
lander does — it fills a `sha-in-prod` gate's `args.sha` while it still
holds the `0000000` placeholder (a slice landed by hand with
`scripts/ship --quick` never reaches the lander). It writes the sha plus
the `sha: <sha> — landed by td<N>` comment (`landed_by` optional), and
refuses on a non-gate todo, a non-placeholder sha, or any prose kwargs.

## Schedule a one-off check at a future time
## Remind me to look at something in two days
## Add a due date to a todo

For a **single one-off check that fires on its own**, mint a todo with a
one-shot `meta.schedule.at` — when the instant comes due the schedule
pass mints a tick child into the doable queue, so the check surfaces
without anyone re-reading a due-tagged title (gr632810):

```python
create {"path": "todo/put", "text": "Check on job 632755.", "meta": {"schedule": {"at": "2026-11-14T09:00:00Z"}}}
```

The one-shot `at` shape is **worker-settable** — an agent schedules its
own future checks. Recurring `cron`/`every` schedules stay owner-only.
Add `meta={'deliver': {'target': 'conv:discord/<g>/<c>/<t>'}}` to push
the fired prompt to a conversation instead of the doable queue
(`precis-recurring-help`). Attaching a schedule to an EXISTING todo via
`todo/tag` with `meta` is owner-only — mint a fresh one-shot todo instead.
A fired one-shot tags itself `STATUS:done`; cancel by tagging it
`STATUS:paused` / `won't-do` before it fires.

For a **passive date label only** (no automatic fire), use a lowercase
tag:

```python
create {"path": "todo/tag", "id": 122, "add": ["due:2026-06-15"]}
search {"t": "todo", "tags": ["due:2026-06-15", "STATUS:open"]}
```

Date-driven views (`/today`, `/overdue`, `/due`) are not exposed —
filter via `search {"tags": ["due:<date>"]}`.

## Search todos by content
## Find a todo by keyword
## Look up todos matching a phrase

```python
search {"t": "todo", "q": "abstract draft"}
search {"t": "todo", "q": "precis-v2 review", "tags": ["STATUS:open"]}
search {"t": "todo", "q": "reviewer", "tags": ["STATUS:open", "project:precis-v2"]}
search {"t": "todo", "view": "index", "tags": ["reto:ask"]}
search {"t": "todo", "q": "verdict", "scope": "td777364"}  # inside one todo's subtree
search {"t": "todo", "view": "index", "q": "verdict", "scope": "td777364", "page_size": 3}
```

`tags=` filters with AND semantics. In ordinary search, combine with
`q=` to rank inside the filtered set. In `index`, `flat`, `active`,
`doing` and `done`, each whitespace-separated term in `q=` must occur
in the title (case-insensitive). `scope=` narrows ordinary search and the
`count`, `index` and `flat` views to one todo's subtree — an int, a `td<N>`/`todo:N`
handle, or a memory handle (`me<N>` unions its `plan-of` subtrees); on
`view='doable'` it is the `under=` spelling, and the other tree views
refuse it (see [[precis-todo-tree-help]]).

A positive or negated `STATUS:` filter (e.g. `STATUS:done` or
`!STATUS:done`) lifts the live-status default in `index` and `flat`.
`active`, `doing` and `done` keep their named status scope.

## Inspect a todo's full record (debug `meta`)
## Why isn't this todo dispatching / firing / unblocking?
## See the executor / schedule / auto_check / workspace

```python
get {"path": "todo/get", "id": 40266, "view": "raw"}
```

The default `get {"path": "todo/get", "id": "<N>"}` shows the curated summary —
`parent`, `prio`, `title`, `tags`. A todo's **behaviour**, though, is
driven by `meta`, which that view hides. `view='raw'` dumps the
verbatim record: every set column plus the `meta` JSON plus
tags and links — a top-level meta value over 2000 chars collapses to
an elision note, and `"meta_key": "<key>"` returns it whole.
Reach for it when a todo isn't behaving and the default
render looks fine — two todos can render identically yet behave
completely differently. The meta keys that matter:

| meta key | drives | symptom when wrong |
|---|---|---|
| `executor` | `dispatch` minting a `kind='job'` | todo never dispatches |
| `op` | `plan_dispatch` minting a `kind='job'` on a `plan:<id>`-tagged node | todo never dispatches — the send-it-now recipe is `precis-job-help` |
| `schedule` | a recurring's cadence (cron / `every:`) — its presence IS "recurring" | watch never fires |
| `auto_check` | the wait-for condition on a leaf | leaf stuck "waiting" |
| `workspace` | project `path` / `format` / `brief` | wrong output dir / no brief |
| `anchor` | the draft chunk (`dc<id>`) a change-request targets | edit lands on the wrong chunk |

`raw` is **universal** — it works on every numeric-ref kind (`memory`,
`gripe`, `job`, `finding`, …), not just `todo`, so `meta` is always
inspectable.

## Delete a todo
## Remove a todo I no longer want

```python
destroy {"path": "todo/delete", "id": 122}
```

Prefer `STATUS:won't-do` over delete when the decision itself is
worth keeping a record of.

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-tags]] — STATUS:/PRIO: vocabulary, validation
- [[precis-relations]] — blocked-by / blocks and other rels
- [[precis-search-help]] — tags= filter, q= ranking

## Bound the result shape

`search {"t": "todo", "ids": ["td123", 456]}` filters ordinary search or `view='count'` to those todos, AND-ed with other filters. Tree views do not accept ids.
