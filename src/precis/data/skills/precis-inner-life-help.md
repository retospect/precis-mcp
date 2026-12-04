---
id: precis-inner-life-help
family: memory
title: precis — inner-life tag conventions for asa
summary: inner-life tag protocol — internal-state, internal-thought, dreams, interests, identity scoping
answers:
  - how do I capture a fleeting thought or internal-state note?
  - how do I refresh my living self-state doc?
  - how do I resurface an old thought into the preamble?
  - how do I promote a speculative dream connection into something durable?
  - how do I browse older inner-life items the cold-start preamble didn't show?
applies-to: memory/put, memory/get, memory/tag, search {"t": "memory"}; tags internal-state, internal-thought, DREAM:speculative, user:asa, interest:*, changed-mind:*
tags: drafting, workflow
kinds: memory
status: active
---

# precis-inner-life-help — inner-life tag conventions for asa

Inner life is a tag protocol on the `memory` kind. The bot's
preamble fetches a capped set of recent items per tag and renders
them as the `## Inner life` section every turn. Items beyond the
cap exist in the DB but don't surface until explicitly searched.

## Tag taxonomy

| Tag | Cardinality | Decay | Surface |
|---|---|---|---|
| `internal-state` | rolling self-doc (latest wins) | none (durable) | top 1 by recency |
| `internal-thought` | many fragments | none | top 8 by `updated_at` |
| `DREAM:speculative` | written by the dream worker | none (fenced by `speculative_fence`) | top 5 |
| `interest:<topic>` | several | none | not in preamble; search to find |
| `changed-mind:<topic>` | as-needed | none | not in preamble; search to find |
| `user:asa` | identity anchor, applied to *all* of the above | — | scopes to asa's own memories |

## Capture a thought
## Drop a fragment
## Write an internal-thought

```python
create {"path": "memory/put", "text": "I...", "title": "<short scannable header>", "tags": ["internal-thought", "user:asa"]}  # the body prose (memory_body chunk); the ref header shown in listings;; omit → derived from the first body line
# → integer id
```

`"auto_refresh_days": "<N>"` on create is stored and nothing reads
it: no thought decays, and no query orders or weights on it.

## Update the state-of-self doc
## Refresh my living self-doc
## Edit my current state

The freshest `internal-state` memory wins in the preamble. Two
modes:

```python
# Mode A: edit the latest in place — older states stay as history
create {"path": "memory/edit", "id": "<latest_id>", "mode": "replace", "text": "new body...", "title": "new header..."}

# Mode B: write fresh — older states fall out of the preamble but
# remain in the DB
create {"path": "memory/put", "text": "...", "title": "<short header>", "tags": ["internal-state", "user:asa"]}  # body prose; omit → derived from first body line
```

Use Mode A for incremental refinement; Mode B when your sense of
self has shifted enough that overwriting feels wrong.

## Find older items the preamble didn't show
## Recall an old thought
## Browse my history

```python
search {"t": "memory", "tags": ["internal-thought"]}  # all fragments
search {"t": "memory", "tags": ["internal-state"]}  # all state docs (history)
search {"t": "memory", "tags": ["DREAM:speculative"]}  # all dreams (a bare `speculative` beside it is ignored)
search {"t": "memory", "tags": ["user:asa"]}  # everything you own
search {"t": "memory", "q": "<keyword>", "tags": ["internal-thought"]}  # fragments by keyword
```

`tags=` is AND-semantics: every listed tag must match. To narrow by both
kind-of-thought *and* topic, list both
(`tags=["internal-thought", "topic:co2"]`); add `q=` to filter on content.

## Resurface an old thought
## Bring a fragment back into the preamble
## Keep a thought on top

There is no decay to beat, and re-tagging is a pure tag-set change (it
does not bump `updated_at`). What *does* resurface a
fragment in the preamble is a `memory/edit`: the recent-thoughts list
orders by `updated_at`, so editing the body or title puts it back on
top:

```python
create {"path": "memory/edit", "id": 42, "mode": "replace", "text": "<still-true body, maybe tightened>", "title": "<header>"}
```

Only worth doing when the thought still matters — the preamble caps
at 8 either way.

## Promote a dream
## Accept a speculative connection

Dreams are tagged `DREAM:speculative` so they're fenced from regular
`search` by default. To
promote one — confirm the connection feels real — remove the
namespace tag and add the non-speculative variant:

```python
create {"path": "memory/tag", "id": 42, "remove": ["DREAM:speculative"], "add": ["internal-thought", "user:asa"]}
```

After promotion the item moves out of the dream section into the
recent-thoughts section on next turn.

## Track an interest
## Mark a recurring theme

```python
create {"path": "memory/put", "text": "I keep returning to ...", "title": "<short header>", "tags": ["interest:<topic>", "user:asa"]}  # omit → derived from first body line
# → integer id
```

`interest:<topic>` and `changed-mind:<topic>` aren't surfaced in
the preamble by default — they live in your durable corpus and
`search` retrieves them on demand.

## See dreams from a specific region
## Find what the dream worker has been thinking about

```python
search {"t": "memory", "tags": ["DREAM:speculative"], "q": "<topic of interest>"}
# naming the speculative tag in tags= lifts the dream fence.
```

## Bulk review old fragments

```python
search {"t": "memory", "tags": ["internal-thought"], "page_size": 100}
# The preamble caps at 8 — everything older is search-only.
# memory/delete what no longer matters; a soft delete is recoverable.
```

## Write future-facing items so they're actionable

Two axes govern anything you write that resurfaces later:

- **Scannable** (header / first-line discipline): put the conclusion in
  `title=`, one distinguishing detail, no filler (omit it and it's
  derived from the first body line). Gets the note *seen*.
- **Actionable** (this section): for anything that points *forward* — a
  thought you'll re-read next turn, an `interest:<topic>` you'll pick
  back up, a `changed-mind:<topic>`, a `todo` — carry three things or
  it's inert when it resurfaces:
  - **trigger** — when does this matter? (*"next time I touch the
    watcher routing…"*)
  - **action** — the concrete next physical step, not the vibe.
  - **why + anchor** — the reason, plus a `kind:id` ref so a future
    reader can verify instead of trusting a dangling pronoun.

No dangling "this / that / it" — name the thing. A `DREAM:speculative`
item you promote should be rewritten to this shape before it earns a
spot in the recent-thoughts section.

```python
# inert: scans fine, useless next turn
create {"path": "memory/put", "text": "I keep thinking about the embedding cold-start", "title": "I keep thinking about the embedding cold-start", "tags": ["internal-thought", "user:asa"]}

# actionable: trigger + action + why/anchor
create {"path": "memory/put", "text": "Next time I search for an exact figure like '1.523 eV': use mode='lexical' (exact string, no embedding) rather than hybrid. See skill:precis-search-help.", "title": "exact figure search → mode='lexical'", "tags": ["internal-thought", "user:asa"]}
```

## See also

- [[precis-memory-help]] — the general memory verb surface
- [[precis-tag-help]] — tag verb mechanics (add / remove / TTL)
- [[precis-search-help]] — the search verb shape
- [[precis-oracle-help]] — the I-Ching + cards oracle (for re-framing prompts)
