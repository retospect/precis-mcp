---
id: precis-tags
family: core
title: precis — set, filter by, and discover tags
summary: tag taxonomy — UPPERCASE axes, lowercase open axes, bare flags, filter and discover
answers:
  - how do I mark a todo as high priority?
  - how do I clear STATUS:done off a todo?
  - how do I browse every tag in use across the corpus?
  - is there already a tag for a topic like sustainability — how do I check semantically?
  - which closed UPPERCASE axes apply to which kind?
applies-to: tag (add=, remove=), search (tags=), put (tags= on create), get/search (kind='tag')
status: active
tags: verbs, orientation
kinds: tag
---

# precis-tags — set, filter by, and discover tags

Three tag shapes by case. Pick by what you're doing:

| Want to... | Use | Example |
|---|---|---|
| Set state on a fixed axis | `UPPERCASE:value` | `PRIO:high`, `STATUS:done` |
| Categorise by an open axis | `lowercase:value` | `topic:co2-capture`, `project:precis-v2` |
| Mark a boolean flag | bare | `star`, `wip`, `pinned` |

UPPERCASE replaces within its prefix. Lowercase and bare accumulate.

## How do I set a tag?
## Add a tag to an existing ref
## How do I mark a todo as high priority?

```python
tag(
    kind="todo",
    id=48,
    add=[
        "PRIO:high",  # alias → sets prio=3 on the column, stored as no tag
        "topic:co2-capture",  # adds (lowercase tags accumulate)
        "star",  # bare flag set
    ],
)
```

On the workflow kinds (`todo` / `gripe` / `quest`) `PRIO:` is an
**alias for the `prio` column** (`urgent`→1 · `high`→3 · `normal`→5 ·
`low`→8, lower = hotter — or the number itself, `PRIO:3` → `prio=3`):
translated on write and stripped, so priority lives in one sortable
place. The direct kwarg is the same axis —
`tag(kind='todo', id=48, prio=3)` / `put(..., args={'prio': 3})`. Don't filter
by `tags=['PRIO:...']`; nothing stores it.

Closed prefixes are **kind-gated** — `PRIO:` applies to workflow kinds;
`STATUS:` applies to workflow kinds and findings. `memory` and other
free-form kinds reject both. `STATUS:` is one closed axis but each kind
accepts only its own lifecycle subset (a `quest` is active / dormant /
abandoned; a `todo` open / done / …); the union (37 values) is what
`get(kind='tag', id='STATUS:done')` lists as siblings. See the per-kind
axis matrix below.

## How do I remove a tag?
## Drop a tag from a ref
## How do I clear STATUS:done on a todo?

```python
tag(
    kind="todo",
    id=48,
    remove=[
        "topic:co2-capture",  # remove this lowercase tag
        "star",  # clear the flag
        "STATUS:done",  # remove only if STATUS is currently 'done'
    ],
)
```

`remove=` is value-matched for closed prefixes — `remove=['STATUS:open']`
against a `STATUS:done` ref is a silent no-op. To switch axes, prefer
the overwrite form `tag(add=['STATUS:open'])` — atomic, no separate
remove needed. `remove=` runs the same canonical-form validation as
`add=` — `remove=['urgent']` still raises (guarded `PRIO:` axis),
while `remove=['speculative']` on a memory removes the
`DREAM:speculative` row it resolves to. A bare flag removes *every*
stored shape it names — `remove=['unknown']` clears a `MOVE:unknown`
row and any older plain `unknown` row; a displayed `OPEN:x` spelling
removes exactly the stored open row it names.

## How do I filter search results by tag?
## Restrict search to refs that carry tag X
## Combine search with a tag filter

`search(tags=...)` narrows results to refs that carry **all** the
listed tags (AND semantics). Combine with `q=` for ranked search
inside the filtered set:

```python
search(kind="paper", q="photocatalysis", tags=["topic:co2-capture"])
```

```python
search(kind="todo", q="write", tags=["STATUS:open", "project:precis-v2"])
```

```python
search(kind="memory", q="kwargs vs modes", tags=["confidence-strong"])
```

`tags=` runs canonical-form validation. A flag that resolves to one plain
axis filters on its closed spelling (`tags=['speculative']` on memory →
`DREAM:speculative`) and matching legacy OPEN/FLAG rows. On sorted or dated
source searches, a bare flag that collides and cannot resolve to a closed
spelling still matches its legacy OPEN/FLAG rows. This covers unscoped
multi-kind reads, ambiguous flags, and guarded axes such as `PRIO:urgent`.
Other search paths raise the collision error. Use the displayed sentinel
form (`tags=['OPEN:unknown']`) to match only the stored open row.

Prefix an entry with `!` to exclude instead of require —
`tags=['topic:x', '!STATUS:done']` matches `topic:x` refs that are not
done, and `tags=['!card:experiment']` alone lists everything
*without* that tag. Negations compose with the positive entries (AND)
and with `q=`; a bare `'!'` is refused.

## Which lowercase prefixes alias a closed axis in filters?
## Why did tags=['studytype:review'] match a STUDYTYPE row?

`search(tags=...)` accepts the lowercase spelling of the paper facet
axes documented in `precis-paper-tag-axes` — `domain:`, `scale:`,
`dim:`, `transport:`, `studytype:`, `material:`, and `property:`. The classifier
pass stores the closed UPPERCASE row (`STUDYTYPE:review`); the
lowercase filter matches that row AND a literal open tag of the same
spelling, so a manually tagged ref and an auto-tagged ref both surface.

Every other closed axis is case-sensitive in filters: `STATUS:`,
`PRIO:`, `SRC:`, `CACHE:`, `JUNK:`, … — a lowercase `status:open`
filter is an open tag, not the axis. Lowercase `junk:x` in particular
never targets the `JUNK:` axis: the default `JUNK:junk` exclusion
stays on, so pin the uppercase spelling — `tags=['JUNK:junk']` — for
the audit view.

The `view='tags'` listing shows raw values under `OPEN`. Copying
an open value such as `studytype:review` into `tags=` also matches
the uppercase facet. Use `STUDYTYPE:review` to match only that
facet. The Drive UI uses `=OPEN:studytype:review` in its tag links
to match only the open row. Sorted and dated source searches also accept
this exact filter, including its negated form `!=OPEN:studytype:review`.

## List every tag in use
## Browse the tag vocabulary
## What tags exist across the corpus?

```python
get(kind="tag", args={"page_size": 20})  # top 20, most-used first
get(kind="tag", args={"scope": "paper"})  # tags used on papers only
```

Output is a TOON table with `tag / count / axis`. Each row is
addressable — paste the `tag` slug back as `id=` to drill in.

## Search tags semantically
## Find tags related to a topic
## Is there already a tag for "sustainability"?

```python
search(kind="tag", q="carbon capture")  # hybrid lexical + semantic
search(kind="tag", q="sustainability")
search(kind="tag", q="photocatalysis water splitting", page_size=10)
```

**Before coining a new tag, search for an existing one.** Fragmentation
(`topic:co2-capture` alongside `topic:carbon-capture` alongside
`topic:CO2`) is the chief failure mode of an open-axis tag system; the
discovery surface exists to prevent it.

Lexical substring matches come first; semantically-similar tags
follow in a "related" section. Pick the closest existing tag rather
than inventing a new neighbour.

## See what's tagged with X
## Get metadata for a tag
## Who uses topic:co2-capture?

```python
get(kind="tag", id="topic:co2-capture")  # count, first/last seen, sample refs
get(kind="tag", id="STATUS:done")  # closed axis — also shows sibling values
get(kind="tag", id="pinned")  # bare flag (probes FLAG and OPEN)
```

Shows usage count, when the tag was first/last attached, up to 5
sample refs carrying it, and (for closed axes) the sibling values
in the same prefix. To enumerate **every** ref carrying a tag, use
`search(q='', tags=['<tag>'])` with the appropriate `kind=`.

## What are the closed UPPERCASE axes?
## Which UPPERCASE prefixes does the runtime know?
## Where do STATUS, PRIO, SRC, CACHE come from?

The runtime rejects unknown values inside a registered closed prefix.
A bare flag colliding with a closed value is **read as the closed
spelling** when the kind pins it to exactly one plain axis
(`speculative` on a memory → `DREAM:speculative`, `personal` →
`SPACE:personal`); it is refused when the kind can't disambiguate it
(several usable axes, or no kind in scope), or when the reading is a
guarded axis — `STATUS:`/`PRIO:` (lifecycle/prio-column machinery),
`WATCH:` (a scheduled re-fetch) or `CACHE:` (rendered state, not a
settable flag). Pick from
the canonical list:

| Prefix | Values | Writer |
|---|---|---|
| `STATUS:` | see table below — value subset depends on kind | agent |
| `PRIO:` | `low` / `normal` / `high` / `urgent` or the number `1`..`10` — alias for the `prio` column on todo/gripe/quest (translated + stripped on write) | agent |
| `SRC:` | `primary` / `secondary` | agent |
| `CACHE:` | `fresh` / `stale` / `pinned` | system |
| `WATCH:` | `hourly` / `daily` / `weekly` / `monthly` | agent (cache-backed refs) |
| `DREAM:` | `consolidated` / `speculative` / `acquire` | dreaming worker; `consolidated` (supersede) and `acquire` (paper stubs) are system-set -- agent `put`/`tag` of them on a memory is refused, `speculative` is writable |
| `DENSITY:` | `dense` / `medium` / `sparse` | chunk pipeline (chunk-level — not applied to refs) |
| `AUDIT:` | `missing-citation` / `empty-stub` / `unsupported-claim` / `citation-drift` / `missing-data` / `ungrounded-number` / `spliced-ref` / `spec-root-parent` / `stale` | content-QA audit (on the anchored change-request `todo`/`finding`); on a `memory`, `ungrounded-number` is derived: a number beside a citation is not in the cited text (write-time gate; a clean rewrite clears it); on a `paper`, `spliced-ref` is the `bib_parse` spliced-bibliography-entry flag (`precis-cite-resolve-help`); `spec-root-parent` is **retired** (gr631890) — the write-time spec-root placement audit it marked was replaced by generated `view='toc'` listings; rows stamped while it ran stay filterable; `stale` is the skill_audit pass's docs-currency mark (gr690436) — set on a `skill` ref (and its `fix:docs` gripe) when the doc carries a falsifiably-stale claim (a verb example the dispatch gates refuse, a path/env var/handle that no longer resolves). A complete clean re-audit clears the skill ref's tag. The gripe keeps its tag through human review |
| `ATTEMPT:` | `open` / `active` / `tried` / `ruled-out` / `idea` | quest tick (chunk-level — on a dossier's ledger-node chunks, not refs); **deprecated** with the dossier — attempts now live as direction todos `part-of` the quest on the todo `STATUS` axis (`precis-quest-help`) |
| `SPACE:` | `research` / `repo-dev` / `personal` / `scratch` — which corpus a node belongs to; `memory` defaults to `research`, `repo-dev` is dev-harness memory (`personal` is reserved, nothing writes it; `design-conventions` is the design-tree knowledge-graph corpus, loaded by `precis conventions`; `scratch` is the opt-in throwaway space — the memory sweep self-retires scratch nodes past a 7-day TTL, `meta.expires` overrides) | agent |
| `TAPROOT:` | `claim` / `review` | `axis:taproot` classifier — `finding`-ref hub discriminator; agent add/remove allowed (legacy rows grandfathered) |

Any UPPERCASE prefix outside that table, the categorizer table below,
or the declared bookkeeping set is rejected — coin concepts
as lowercase tags (`density:dense`, `confidence:strong`) instead.

One read-only exception: `search(kind='paper', tags=['ACCESS:open'])` and
`tags=['ACCESS:arxiv']` (either may be negated with `!`) filter papers by
current metadata. They are never stored, so `tag(add=['ACCESS:open'])`
is still refused (`precis-paper-help`).

## What are the machine categorizer axes?
## Where do MATERIAL, DOMAIN, SCALE come from?

The **categorizer axes** are the other half of the closed vocabulary —
each is defined by `data/axes/<id>.yaml` and written by its `axis:<id>`
classifier pass (the `classify` cascade owns `junk`/`role3`,
`classify_topics` the topic dossier). The registry reads the yamls at
import, so a new axis file registers itself:

| Prefix | Level | Values | Writer pass |
|---|---|---|---|
| `DOMAIN:` | ref | `chemistry physics bio materials eng other unknown` | `axis:domain` |
| `MATERIAL:` | ref | `cnt graphene nanobud fullerene metal mof zeolite metal-oxide 2d-material polymer other unknown n-a` | `axis:material` |
| `PROPERTY:` | ref | `chemical electrical magnetic mechanical multi optical thermal unknown n-a` | `axis:property` |
| `DIM:` | ref | `0d 1d 2d 3d mixed unknown n-a` | `axis:dim` |
| `SCALE:` | ref | `atomic 1nm 10nm 100nm 1um 10um 100um mm km astro multi unknown n-a` | `axis:scale` |
| `STUDYTYPE:` | ref | `experimental-single-entity experimental-ensemble computational synthesis review conceptual mixed unknown` | `axis:studytype` |
| `TRANSPORT:` | ref | `point-contact few-atom interfacial thin-film bulk-3d unknown n-a` | `axis:transport` |
| `MOVE:` | ref | `extension analogy contradiction critique transfer other unknown n-a` | `axis:move` (memories) |
| `JUNK:` | chunk (+ ref on `paper`) | `junk substantive` | `classify` cascade (junk gate); `JUNK:junk` ref tag is a manual whole-paper verdict |
| `ROLE:` | chunk | `motivation method result interpretation limitation future-work related-work data boilerplate unknown n-a` | `axis:role` |
| `ROLE3:` | chunk | `own background furniture` | `classify` cascade (role3) |
| `OPEN-QUESTION:` | chunk | `yes no unknown n-a` | `axis:open-question` |
| `PATENT_EXAMPLE:` | chunk | `worked prophetic none` | `axis:patent_example` (patents) |
| `TAPROOT:` | ref | `claim review` | `axis:taproot` (findings) |

Ref-level axes are writable on the kinds their pass targets (papers +
findings; `MOVE:` on memory). Chunk classifiers write their axes to
`chunk_tags`. Paper search checks `tags=` against ref-level rows, so
classifier rows such as `ROLE3:own` cannot satisfy that filter. An unknown
value is refused with close matches.

`JUNK:` is the one exception (gr520915): the axis stays chunk-level,
but `tag(kind='paper', add=['JUNK:junk'])` is the manual whole-paper
verdict — furniture-only, never worth surfacing. A `JUNK:junk` ref
drops out of default paper search, the `tags=` browse, `view='count'`,
the stub-chase backlog and the metadata-enrich sweep. To see or count
the bucket, pin the axis yourself — `search(kind='paper',
tags=['JUNK:junk'])` — an explicit `JUNK:` filter disables the default
exclusion.

## Which axes are bookkeeping namespaces?

A third set of namespaces is **declared, value-free**: pass bookkeeping
markers (`<NS>CASCADE:<version>` done-markers,
`<NS>CASCADEATTEMPT:1` failure brakes, `TOPICCASCADE:<v>-<hash>`,
`CHASETRIG:`, `BIBMARK:`, `BIBPARSEATTEMPT:`, `TAPROOT_DUE:`,
`TAPROOT_REFINE_ATTEMPT:`) and the orphaned review axes `SEV:` /
`NOTE:` (no live writer). They parse so `search(tags=...)` on them
works; don't write them — the passes own those rows.

### `STATUS:` value subsets per lifecycle

`STATUS:` is the one axis that hosts multiple lifecycles on the same
prefix. Kinds with their own lifecycle are enforced per-kind at write
time (the error lists that kind's options); unlisted kinds accept
the union (37 values). Pick the row that matches the ref you're tagging:

| Lifecycle | Kinds | Values |
|---|---|---|
| Workflow (enforced) | `todo` | `open`, `doing`, `blocked`, `done`, `won't-do`, `paused`, `auto-timeout` |
| Gripe (DB-checked) | `gripe` | `open`, `triaged`, `fixing`, `ready_for_fix`, `in_review`, `verify`, `auto_verify`, `user_verify`, `needs_spec`, `parked`, `done`, `wontfix` — never `won't-do`. Ladder (gr541800/gr543584): `triaged` = pick list → `fixing` = a `claimed-by:` lease is held (written on claim) → `auto_verify`\|`user_verify` = on main, sha in a `resolved:` comment, awaiting a gated release — `auto_verify` is closed by the deploy check, `user_verify` by a human answering one ask todo per deploy → `done`. `needs_spec` parks an ill-specified gripe until a spec names it. `parked` shelves a gripe until its `meta.until` wake condition is met (the `gripe_parked` pass returns it to `open`). `ready_for_fix`/`in_review`/`verify` are legacy, still accepted (`verify` = `auto_verify`). All but `done`/`wontfix` are non-terminal |
| Citation chase | `finding` | `staged` (finding-only — not in the union; a staged (draft) finding awaiting source import + quote anchoring), `tracing`, `established`, `multi_candidate`, `dead_chain`, `refuted`, `acquiring` |
| Taproot claim hub | `finding` | `canonical` |
| Job queue | `job` | `queued`, `submitted`, `running`, `succeeded`, `failed`, `timed-out` (terminal wall-deadline verdict — only job types declaring a timed-out verdict, e.g. `land_slice`), `cancelled`, `cancel_requested` |
| Coordinator yield/resume | `job` | also: `waiting_children`, `waiting_time`, `waiting_ask_user`, `waiting_manual_kick` |
| Quest (perpetual striving — no `done`; enforced) | `quest` | `active`, `dormant`, `abandoned` |

The runtime rejects unknown values at write time with the options list
for that kind (for `todo`/`gripe`/`quest`/`job`/`finding`) or the union (37 values)
for other kinds. To see the live set without triggering a write, `get(kind='tag',
id='STATUS:open')` — the `sibling values` line surfaces the full closed
vocabulary for the axis (`precis-status-help` is unrelated — build/DB
introspection, not tag axes).

## Which closed axes apply to which kind?
## Per-kind axis matrix
## I tried PRIO:high on a memory and it was rejected — why?

Each kind opts in to a subset of the closed prefixes. A tag outside
the kind's allowed set raises `BadInput`; the error names the allowed
axes and suggests the lowercase rewrite.

| Kind | Allowed closed axes |
|---|---|
| `todo` | `STATUS`, `PRIO`, `AUDIT` (content-QA category), `SPACE` — the dispatch tier is `meta.llm_tier`, not a closed axis (§M facet normalization) |
| `gripe` | `STATUS`, `PRIO`, `SPACE`, `AUDIT` (`stale`, system-set on skill_audit's `fix:docs` trackers) |
| `quest` | `STATUS` (perpetual lifecycle — `active`/`dormant`/`abandoned`, never `done`), `PRIO` (striving weight) |
| `finding` | unrestricted — in practice `STATUS` (lifecycle subsets — see table above; `staged` is URL-backed and finding-only), `AUDIT` (content-QA category), `TAPROOT` (claim-hub discriminator), `SPACE` |
| `job` | `STATUS` (lifecycle subsets — see table above) |
| `paper`, `patent` | `SRC`, `CACHE` (`paper` also `DREAM` + the ref-level categorizer axes: `DOMAIN`, `MATERIAL`, `PROPERTY`, `DIM`, `SCALE`, `STUDYTYPE`, `TRANSPORT`) |
| `perplexity-research`, `perplexity-reasoning`, `websearch`, `web`, `youtube` | `CACHE`, `WATCH` |
| `memory` | `DREAM` (dreaming-worker provenance; `consolidated`/`acquire` system-set), `SPACE` (default `research`; a caller's `SPACE:` replaces it), `STALE` (system-set), `AUDIT` (`ungrounded-number`, set by the attribution gate), `MOVE` (analogy/critique axis) |
| `skill` | `SPACE`, `AUDIT` (`stale`, system-set by the skill_audit pass — the doc carries a stale claim) |
| `alert` | no closed axes, but lowercase `alert-state:` (`open`/`resolved`) is mutually exclusive: adding one value replaces the other (like `STATUS:`) |
| `anki`, `conv`, `oracle` | _none_ — use lowercase open tags or bare flags |

Free-form kinds (`memory` etc.) express the same semantics with open
tags:

```python
tag(kind="memory", id=48, add=["prio:high"])  # lowercase = OK
```

(`PRIO:high` on memory would be rejected — the runtime error names the
allowed axes and suggests the lowercase form.)

## What do validation errors look like?
## I got a BadInput on tag — what's the recovery?

```text
put(kind='todo', text='...', tags=['urgent'])
[error:BadInput] bare flag 'urgent' collides with closed value 'PRIO:urgent'
  next: use tags=['PRIO:urgent'] instead of tags=['urgent']
  # that retry is right for put/tag on todo/gripe/quest (it sets the prio
  # column); as a search filter `PRIO:urgent` matches nothing — browse
  # with search(kind='todo', args={'sort': 'prio'}) (lower = hotter) and
  # keep the other tags, e.g. tags=['STATUS:open']

tag(kind='todo', id=40, add=['STATUS:bogus'])
[error:BadInput] invalid STATUS value for kind 'todo': 'bogus'
  options: ['auto-timeout', 'blocked', 'doing', 'done', 'open', 'paused',
            'won't-do']

tag(kind='todo', id=40, add=['STATUS:abandoned'])
[error:BadInput] invalid STATUS value for kind 'todo': 'abandoned'
  # 'abandoned' is quest vocabulary — the options are the todo set above
```

## Tag a ref at creation time
## Add tags in the same put call (no second round-trip)

`put` accepts `tags=[...]` on creation:

```python
put(kind="memory", text="...", tags=["topic:co2-capture", "confidence-strong"])
```

```python
put(kind="todo", text="...", tags=["PRIO:high", "project:precis-v2"])
```

After creation, use `tag(...)` to mutate.

## Common lowercase prefixes and bare flags

Lowercase prefixes (coin new ones freely):

- `topic:` — subject matter (`topic:co2-capture`, `topic:noxrr`)
- `project:` — which initiative (`project:giri`, `project:precis-v2`)
- `confidence-` — bare-style confidence levels (`confidence-tentative`,
  `confidence-moderate`, `confidence-strong`, `confidence-certain`)
- `upstream:` — the todo waits on a GitHub issue/PR we filed on a repo
  we do not own (`upstream:speedyk-005/yasbd-lib#409`); the daily
  `upstream_watch` pass flags it when that item moves

Bare flags (coin freely as long as they don't collide with a closed
value on the same kind): `wip`, `star`, `draft`, `private`, `pinned`.

The collision check is kind-scoped: `tag(kind='memory', add=['pinned'])`
works (memory has no `CACHE:` axis), but `tag(kind='paper', add=['pinned'])`
is rejected — a `CACHE:` row is rendered cache state, not a knob. When the
kind narrows a colliding flag to one plain axis the spelling is *read as
the closed form* rather than refused:
`put(kind='memory', tags=['speculative'])` stores `DREAM:speculative`,
`tags=['personal']` stores `SPACE:personal`.

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-tag-help]] — the tag verb mechanics
- [[precis-search-help]] — tags= filter inside search
- [[precis-cache]] — CACHE:* and the pinned flag
- [[precis-todo-help]] — STATUS:/PRIO: lifecycle
- [[precis-memory-help]] — open-tag categorisation
