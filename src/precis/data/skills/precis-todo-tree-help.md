---
id: precis-todo-tree-help
family: work
title: precis — hierarchical todo tree (strategic / tactical / subtask)
summary: the todo tree — strategic/tactical/subtask levels, doable rotation, halt/ask-user yielding
answers:
  - how do I add a strategic root or a project?
  - how do I split a todo into subtasks?
  - what's the dashboard view for my project's tree?
  - I'm stuck on a leaf — how do I decompose it?
  - how do I attach a longer spec or acceptance criteria to a todo?
applies-to: todo/get, todo/put, todo/delete, todo/tag, todo/link, search of todo; tree views
tags: [workflow, troubleshooting]
kinds: [todo]
status: active
---

# precis-todo-tree-help — the hierarchical todo tree

Built on top of the todo kind. Every todo is a node; an optional
`parent_id` wires it under another todo to form a tree. The tier is
written as one enum — `meta={'tier': 'strategic'|'tactical'|'subtask'}`
on `todo/put` or `todo/tag` — and stored as two boolean facet fields
(`rotation_root` marks a strategic root, `worker_mintable=false` marks
tactical; you may still write the booleans directly, but not together
with `tier` in one call). The default (nothing set) is an ordinary
worker-mintable subtask; `recurring` is not a settable tier — it is
derived from `meta.schedule` presence:

```
strategic root  (owner-only, tier='strategic')
  └─ tactical    (owner-only, tier='tactical')
      └─ subtask (worker-owned default — no tier/facets set)
         └─ subtask
            └─ ...   (depth-10 wall)
```

Branches (todos with children) are **outcomes** — the first line
reads "what does done look like." Leaves (no children) are **next
physical actions** — first line is an imperative ("Draft setup
paragraph using found papers"). Promotion (a leaf grows children)
and demotion (children deleted) are the same operation in either
direction; no kind change, no migration.

If you are working a leaf, see `precis-decomposition-help` for the
GTD interrogation and the split-vs-block-vs-wait rule. The skill
also covers the depth-10 wall and how to recover from it.

## Add a strategic root (owner only)

```python
create {"path": "todo/put", "text": "Build the nanocube AI compute platform.", "meta": {"tier": "strategic"}}
```

Strategic and tactical tiers are gated: workers (`PRECIS_SOURCE`
starting with `asa-` or `fleet-`) cannot create or mutate them. CLI
sessions,
interactive Python, and the precis-web UI (`web:owner`) pass through.
Promoting/demoting an *existing* todo's facets after creation goes
through `todo/tag` with `meta` (`todo/tag` already carries non-tag state via
`prio=`, so this follows the same precedent), same owner-only gate.

Workers may **propose** a tactical via the open `proposed-tactical`
tag for owner triage:

```python
create {"path": "todo/put", "text": "Write the boxel paper", "parent_id": 42, "tags": ["proposed-tactical"]}
```

## Add a child under an existing todo

```python
create {"path": "todo/put", "text": "Draft setup paragraph (4-6 sentences).", "parent_id": 98}
```

`parent_id` validates: the parent must exist, live (not soft-
deleted), and be a `todo`. Cycles are rejected at write time
(self-reference via repeated re-parent paths). The chain may not
exceed 10 deep — if you hit the wall, attach a `waiting-for:*` tag
or a `blocked-by` link instead of splitting further.

**This can auto-dispatch real compute.** A parented `todo/put` that doesn't
set `meta.llm_tier` / `meta.executor` / `meta.schedule` /
`meta.auto_check` itself defaults to `meta.llm_tier='opus'` — a leaf
with no auto-run signal would otherwise sit `open` forever, so a
generated child is made to actually run (the create ack states the
stamp when it happens). `dispatch` mints a `plan_tick` job for any
`llm_tier`-set todo, so the child above can start a real (billed)
planner run before you've finished setting it up. Pass
`"meta": {"llm_tier": null}` — or any explicit tier you want — to opt
out deliberately, or `"manual": true` on the create to suppress the
default stamp in one flag (gr660003: the right shape for a hand-written
backlog/review item that must stay inert); a bare `parent_id=` write
does not opt out. Cancel a job already dispatched:
`create {"path": "job/tag", "id": "<job_id>", "add": ["STATUS:cancel_requested"]}`
(`precis-job-ops-help`).

## Attach a details body to a todo

The `text=` title is the header — keep it a short imperative. For
longer context (a spec, acceptance criteria, a plan), pass an optional
`body=`; it lands in a `todo_body` chunk (embedded + keyworded, so it's
searchable) and renders under the title on `get {"path": "todo/get", "id": "<N>"}` —
`view='body'` reads it alone, untruncated.
The tree / doable / attention views still show only the title.

```python
create {"path": "todo/put", "text": "Wire the export endpoint.", "body": "Accept ?format=csv|json. 404 on unknown format. Stream for >10k rows. See the design note in me812."}
# rewrite it later:
create {"path": "todo/edit", "id": 42, "mode": "replace", "body": "updated acceptance criteria"}
# or rewrite both at once:
create {"path": "todo/edit", "id": 42, "mode": "replace", "text": "new title", "body": "new body"}
# text= alone retitles and keeps the body; clearing takes an explicit body='':
create {"path": "todo/edit", "id": 42, "mode": "replace", "body": ""}
```

## Dashboard: strategic roots and 7d accounting

```python
search {"t": "todo", "view": "roots"}  # one row per strategic
search {"t": "todo", "view": "strategic"}  # strategic + tactical layer
search {"t": "todo", "view": "projects"}  # strategics that own a workspace
search {"t": "todo", "view": "active"}  # flat list: open+doing+blocked+paused
search {"t": "todo", "view": "doing"}  # flat list: in-progress only
search {"t": "todo", "view": "done"}  # flat list: completed
```

`view='roots'` shows past-tense accounting only: how many leaves
got marked done in the last 7 days per strategic, and which
strategic is up next (lowest picks among active strategics). No
forecasts, no ETAs.

## Projects (a strategic root with a memory hub)

A project is a strategic todo root. Its prose lives in a hub memory with
section memories linked `part-of` the hub, or in a bound draft. Search
`search {"t": "memory", "tags": ["project:<slug>"]}` and follow navigation links
before writing. See [[precis-memory-help]].

`meta.workspace` is optional export-home metadata: a directory, format and
standing brief inherited by descendants. It does not make files the source
of project content. A root carrying it is auto-stamped `rotation_root=true`.
Compile/export the bound draft only when requested. For example:

```python
create {"path": "todo/put", "text": "Write the nanotrans review.", "meta": {"llm_tier": "opus", "workspace": {"path": "projects/nanotrans_auto", "format": "tex", "entrypoint": "main.tex", "brief": "Terse, IEEE voice. Cite primary sources only. Do NOT speculate beyond the corpus."}}}  # relative to PRECIS_ROOT; 'tex' | 'md'
```

What you get for free:

* Every ref minted under the project (todos, citations, findings,
  files) is auto-tagged `project:<slug>` — so
  `search {"tags": ["project:nanotrans_auto"]}` returns the whole project
  surface across kinds. The slug is the basename of the workspace path.
  Stamped on the owner path too, not just inside a planner tick.
* The `brief` rides into every descendant's planner context as a
  `## Project context` block, so a deep leaf works to the project frame
  without you repeating it in each child body.
* `view='projects'` lists every project with its open-todo count, file
  count, and the first line of its brief.

Edit the brief later with `todo/edit` or `todo/put` on the root's `meta.workspace`;
new descendants inherit the updated block.

## Drill into a subtree

```python
get {"path": "todo/get", "id": 42, "view": "tree"}  # ASCII subtree under td42
```

"Everything under this todo" is two different reads:
`get {"path": "todo/get", "id": "<N>", "view": "tree"}` answers **the subtree** — every
level, status icons, one call; `search {"t": "todo", "view": "doable", "under": "<N>"}` answers **what can I claim under it** — the open
leaf set only. An `under=` on a search view that is not `doable`
refuses with a next: list pointing at both (gr676953).

Tree icons: `○` doable · `▶` doing · `◀ claimed-by:<x>` claimed ·
`⏸` waiting / paused / ask-user · `✓` done · `✗` won't-do ·
`⚙` job (execution attempt under a todo parent).

## Read a todo's task scratch — view='scratch'

```python
get {"path": "todo/get", "id": 42, "view": "scratch"}
```

One line per live `SPACE:scratch` memory the todo owns through the
`scratch-for:td42` tag — handle + the note's first line. This is the
close-out read: the agent closing the task scans every probe and dead
end in one call and decides what to promote before the owner-close
expiry dissolves the rest. Ownerless scratch and other tasks' scratch
stay out — the owner tag is the partition. The harvest rule itself
(what to post on the todo, and where it is required) lives in
[[precis-gripe-loop-help]]; the scratch space contract in
[[precis-memory-help]] §Scratch memories.

## Doable leaves — what to pull next

```python
search {"t": "todo", "view": "doable"}
search {"t": "todo", "view": "doable", "under": 67}  # within a subtree
search {"t": "todo", "view": "doable", "under": "me568215"}  # a memory scope
search {"t": "todo", "view": "doable", "tags": ["spec:task-aware-routing"]}  # one spec's leaves
search {"t": "todo", "view": "doable", "tags": ["!spec:old-quest"]}  # exclude a tag
```

`tags=` filters the leaf set with the usual search grammar — positive
entries AND, `'!<tag>'` excludes — and composes with `under=`. It is
the way to ask "what's doable in programme/spec X" when the work is
tagged (e.g. `spec:<slug>`).

| Todo search views | Accepted filters | Filters that raise `BadInput` |
|---|---|---|
| `index`, `flat` | `tags=`, `q=` and `scope=` | |
| `active`, `doing`, `done` | `tags=` and `q=` | `scope=` |
| `doable` | `tags=` and `scope=` | `q=` |
| `reto-queue` | `q=` and `"untriaged_only": true` | `tags=` and `scope=` |
| Other tree views | | `tags=`, `q=` and `scope=` |

`under=` scopes by subtree: a todo id/handle lists that subtree's
leaves; a memory handle (`me<N>`) resolves the `plan-of` todos of the
memory and its `part-of` spec roots, then unions their subtrees — so
`get {"path": "memory/get", "id": "me<programme>"}` plus this one search answers
"next doable slice in programme X" when each spec root's plan todo is
bound with `create {"path": "todo/link", "id": "<td>", "target": "me<spec>", "rel": "plan-of"}`.

`scope=` is the same subtree narrowing on the default `q=`/`tags=`
search and the `count`, `index` and `flat` views:
`search {"t": "todo", "q": "…", "scope": "td<todo>"}`
searches only that todo's subtree — a memory handle (`scope="me<N>"`)
unions its `plan-of` subtrees, exactly as `under=` resolves them.
Index and flat apply the subtree filter before the row limit.
On `view='doable'` `scope=` is the `under=` spelling.

"Doable" = leaf with no live children, status open / doing, no
open blocked-by links, no `waiting-for:*` tag, no `ask-user`
tag, no `child-failed:*` tag
(a child job failed and is awaiting
the owner's decision), no live `claimed-by:*` lease (an expired
lease stops excluding, so a dead claimer's work re-surfaces), no
`paused` ancestor, and not a recurring
(`meta.schedule` set) umbrella row. Ordering: `prio` int column ASC,
then least-picked strategic, then ref_id (sibling order). PRIO 1
preempts the 1/N rotation; cron-spawned subtasks default to PRIO 2.

## Take a lease on a leaf before starting work
## Claim a doable leaf before working it

```python
create {"path": "todo/tag", "id": 67, "add": ["claimed-by:asa-worker-3"]}  # one claimed-by: tag per call
```

This is a compare-and-set lease: if another handle already holds a
live lease the call raises `BadInput` naming the holder — pull a
different leaf from `search {"t": "todo", "view": "doable"}` instead.
The lease expires 4h after the last claim; re-issuing the same
`claimed-by:` tag refreshes it.

Release it one of three ways:

```python
create {"path": "todo/tag", "id": 67, "add": ["STATUS:done"], "remove": ["claimed-by:asa-worker-3"]}
create {"path": "todo/tag", "id": 67, "add": ["STATUS:won't-do"]}
create {"path": "todo/tag", "id": 67, "remove": ["claimed-by:asa-worker-3"]}  # hand it back unfinished
```

A lease left to expire releases itself after 4h and the leaf
returns to `view='doable'`. Removing the `claimed-by:` tag drops
the row the lease lives on, so it releases at once — and removal
is not holder-checked: the CAS guard above only refuses a second
*claim*, so any caller may lift another's live lease (an owner
source may also take one over by re-claiming). Clear someone
else's claim only for a dead claimer you cannot wait out, not to
poach live work.

## Pausing a subtree

```python
create {"path": "todo/tag", "id": 98, "add": ["STATUS:paused"]}
create {"path": "todo/tag", "id": 98, "add": ["STATUS:open"]}  # unpause
```

Pause propagates at query time — every doable / strategic / picks
query skips refs whose ancestor chain contains a `paused` branch.
Nothing in the subtree gets touched; counts and decay continue.

## Keep a synthetic todo parked

```python
create {"path": "todo/put", "text": "Synthetic test question", "body": "Test details only.", "tags": ["STATUS:paused", "halt", "test-fixture", "ask-user:test-question"]}
```

Keep `STATUS:paused` and `halt` while testing edits or removing the ask tag;
no executor, tier, schedule or parent is needed.

## Answer an ask-user todo

```python
create {"path": "todo/put", "id": 42, "text": "answer: use CSV for the export"}
create {"path": "todo/tag", "id": 42, "remove": ["ask-user:which-format"], "add": ["STATUS:done"]}  # copy the exact tag; bare may be "ask-user"
```

`todo/put` with `id=` + `text=` appends a comment; a comment starting
`answer:` is the recorded reply the ask readers check (the release
`release-review-wait:` gate, the deploy approval — `precis-work-help`,
gr645663). Record it before removing the ask tag, which closes the row
and releases the human-reply wait. Keeping the wording in the details
body (`create {"path": "todo/edit", "id": "<N>", "mode": "replace", "body": "<body>"}`) is fine on top of the comment,
not instead of it.

## Waiting, blocked, and asks

```python
search {"t": "todo", "view": "waiting"}  # any waiting-for:* tagged leaf
search {"t": "todo", "view": "blocked"}  # open blocked-by link or STATUS:blocked
search {"t": "todo", "view": "ask-user"}  # parked-on-owner-reply leaves
```

- `waiting-for:reviewer-x` — generic external wait. Open tag; any
  value lower-cased is fine.
- `blocked-by` link — the wait target is another ref in the tree
  (`create {"path": "todo/link", "id": "<N>", "rel": "blocked-by", "target": "todo:104"}`).
- `ask-user` — chatter renders these in her
  preamble so the owner sees pending asks at a glance.

## Walk-on-read ancestry

Every `get {"path": "todo/get", "id": "<N>"}` reply includes the full chain from
the strategic root down to the leaf. Cheap (depth ≤ 10) and saves
the agent a follow-up call to figure out why this leaf exists.

## Facet fields + tag vocabulary specific to the tree

The level tier is `meta`, not a tag — write `tier=`, read the booleans:

| `meta` field | Purpose | Who writes |
|---|---|---|
| `tier='strategic'` | Strategic root — the picks-7d rotation unit (stored as `rotation_root=true`) | owner only |
| `tier='tactical'` | Tactical (sub-strategic, non-root) tier (stored as `worker_mintable=false`) | owner only |
| `tier='subtask'` / *(unset)* | Subtask — the worker-mintable default | anyone |
| `schedule={...}` | Scheduled root — presence IS "recurring" (not a settable tier) | owner only — except the one-shot `at` shape, worker-settable at create (gr632810) |

| Tag | Purpose | Who writes |
|---|---|---|
| `proposed-tactical` | Worker's tactical pitch | anyone |
| `claimed-by:<handle>` | Claim lease (CAS) — see "Claim a doable leaf before working it" above. A live lease excludes the leaf from `doable`/dispatch; owner sources may take over a held lease | the claimer |
| `waiting-for:<target>` | External wait | anyone |
| `ask-user` / `ask-user:<question>` | Parked on a human's reply; bare = "any human", `ask-user:<text>` carries the question inline. Add `user:<who>` to address a specific person | anyone |
| `child-failed:<job_id>` | A child job failed; the parent's owner must decide next move (retry / switch / give up). Doable view skips parents with this tag | written by the executor / `JobHandler.tag` on STATUS:failed |
| `halt` | Explicit "robot stay away" marker. Pulls the leaf out of `view='doable'` AND out of the dispatch worker's candidate query. Workers MAY add it (escalation: "I think this needs human eyes / I don't know how to proceed") but only the owner may remove it (the resume edge). Surfaces under `view='attention'` so halted leaves don't vanish. | anyone may add; owner only removes |

Priority is set with the `prio=N` kwarg on `todo/put` and `todo/tag` (1..10, lower =
hotter, default 5). `PRIO:urgent|high|normal|low` in `tags=`/`add=` is
an accepted **alias** (`urgent`→1 · `high`→3 · `normal`→5 · `low`→8),
and `PRIO:<1..10>` is the same axis spelled as the column number —
both translated to the column and stripped, so priority lives in one
place, never a tag row. An explicit `prio=` wins when both are passed;
removing a `PRIO:*` tag clears the column to the default.

The flat list surface (`/recent`, `/open`, `/done`, …) keeps
working — see `precis-todo-help`. This skill adds the tree
discipline on top.

Three review tiers read this tree: `nursery` (per-minute SQL detectors —
`precis-nursery-help`), `structural` (the 6h leaf-pattern review), and
`deep_review` — the weekly Opus archive / prune / rebalance review,
minted by the `deep_review` scheduler cadence.

## See also

- [[precis-todo-help]] — flat todo surface
- [[precis-decomposition-help]] — GTD interrogation, split rule
- [[precis-auto-todo-help]] — meta.auto_check leaves
- [[precis-recurring-help]] — meta.schedule + Watches umbrella
- [[precis-minter-help]] — meta.executor + minter worker
- [[precis-job-help]] — the job substrate
- [[precis-nursery-help]] — hourly review digest tier
- [[precis-tags]] — STATUS / PRIO vocabulary
- [[precis-relations]] — blocked-by / blocks / note-for
