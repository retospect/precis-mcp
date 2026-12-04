---
id: precis-perplexity-help
family: tools
title: precis — Perplexity (websearch / perplexity-reasoning / perplexity-research)
summary: Perplexity Sonar tiers — websearch, perplexity-reasoning, perplexity-research; latency/cost trade-offs, import mode
answers:
  - which Perplexity tier should I use — websearch, reasoning, or research?
  - why did get {"path": "websearch/get", "id": "<number>"} run a paid search instead of a lookup?
  - how do I import a free Perplexity web-UI answer without paying twice?
  - how do I force a fresh Perplexity call instead of the cached one?
  - how do I see what I've already asked Perplexity recently?
  - why did a long Perplexity report vanish while I was paging it with more()?
applies-to: websearch/get, perplexity-reasoning/get, perplexity-research/get (and their put, tag, link), search (t="websearch" | "perplexity-reasoning" | "perplexity-research")
status: active
tags: [external-sources, troubleshooting]
kinds: [websearch, perplexity-reasoning, perplexity-research]
---

# precis-perplexity-help — Perplexity Sonar, three tiers

Three paid, cache-backed kinds wrap Perplexity Sonar at different
price/latency points. All three accept `"mode": "import"` on put (`create {"path": "perplexity-research/put", "mode": "import"}`) so Pro
subscribers can paste a free web-UI answer at $0.

| kind                   | use for                              | latency  | cost/call (no-data fallback) |
|------------------------|--------------------------------------|----------|------------------------------|
| `websearch`            | fast factual lookup, single question | 2–5s     | ~$0.001                      |
| `perplexity-reasoning` | comparison, reasoning, trade-offs    | 5–30s    | ~$0.005                      |
| `perplexity-research`  | long report, landscape survey        | 2–10 min | ~$0.50                       |

The cost/call column is the **no-data fallback** only. The estimate
precis shows at call time (cost trailer, budget gate) is computed from
observed billing — the p90 of the most recent billed `cost_usd` rows
for that tier's model — whenever the cache holds them, so it tracks
real spend instead of this table. Deep-research calls on long prompts
have run past $2.50; treat the research tier as up-to-$3 territory,
not "~$0.50".

## Ask Perplexity a question
## Run a websearch / perplexity-reasoning / perplexity-research call
## I need an answer from Perplexity

```python
get {"path": "websearch/get", "q": "who is the CEO of Anthropic"}
get {"path": "perplexity-reasoning/get", "q": "compare DAC and BECCS for net-negative emissions"}
get {"path": "perplexity-research/get", "q": "landscape of post-quantum signature schemes"}
```

Pass fresh query text in one slot, `q=` or `id=`. Use a stored handle
for a cached read.
The response body carries the answer with inline `[N]` citations and a
trailing `Sources:` block. Each cited URL gets a stub `web` ref on
first render if the URL is uncached. Markers print as `[web:<id>]`.
Read the cited ref with `get {"path": "web/get", "id": "<id>"}`. If it is a stub,
look up its URL with `get {"path": "web/get", "id": "<url>"}` to fetch the page.
Cache hits return the same body for free.
Every answer also prints a `cite as [wx<id>]` (or `rr`/`rz`) pointer —
paste it into a note/memory to auto-link this exact cached answer.

## How do I retrieve an existing websearch ref by its number?

`id=` accepts universal handles — `wx`,
`rr`, `rz` (and `wb`/`yt` for web/youtube). A stored ref's own handle
or bare ref-id reads it back **for free, never upstream**:

```python
get {"path": "websearch/get", "id": "wx170350"}                          # the stored answer, no Sonar call
get {"path": "websearch/get", "id": "170350"}          # same — digits hit the ref-id first
get {"path": "websearch/get", "id": "wx170350", "view": "links"}   # its inbound edges
```

To stop the footgun, a digit string that resolves to **no** stored ref
is **rejected** with a hint instead of spending:

```python
get {"path": "websearch/get", "id": "171157"}
# BadInput: '171157' is a bare number — reads as a ref-id, not a query.
```

- **To retrieve an existing ref by its number**, that number is a
  *ref-id* — name the kind it belongs to:
  `get {"path": "gripe/get", "id": "171157"}`, `get {"path": "todo/get", "id": "171157"}`, `get {"path": "websearch/get", "id": "wx170350"}`,
  or `search {"q": "<q>"}` to find it.
- **To genuinely web-search a bare number** (rare — you almost never
  want this), pass the literal escape:

```python
get {"path": "websearch/get", "q": "171", "literal": true}
```

`"literal": true` also lets `perplexity-reasoning` /
`perplexity-research` search a bare number, and the `"mode": "import"` put
path is exempt (imports are explicit). `literal` on a **handle** is
refused — `get {"path": "websearch/get", "id": "wx170350", "literal": true}` contradicts
itself: the handle already names a stored ref, and its digits are not
query text. Drop `literal` to read it.

Search block handles (`report-slug~section-<hex>`) are also rejected as
`id=`/`q=` queries before a paid call. To read the cached report, use the
slug before `~` with `get {"path": "perplexity-research/get", "id": "report-slug", "no_fetch": true}`; a cache miss refuses to fetch. If absent, find
the original query. `"literal": true` and a `"mode": "import"` put
remain explicit escapes for handle-shaped query text.

## Locate a passage inside a stored websearch/research answer

```python
get {"path": "perplexity-research/get", "id": "rr338200", "q": "parylene 7 µm"}
get {"path": "websearch/get", "id": "<slug>~0..3", "q": "Dario"}   # scope to a range
```

`id=` resolving to a stored row (ref id, `wx`/`rr`/`rz` handle,
`<kind>:<id>`, slug, or `slug~<sel>`) plus `q=` is **find-in-ref**: the
stored chunks are scanned for `q` — the same renderer other kinds use,
with `re:<pat>` and term-wise fallback — and the call is **free**, never
a new Sonar request. An `id=` that resolves **no** cached row combined
with `q=` is refused as ambiguous. An explicitly blank `id=` lists recent
cached reports. Omit `id=` to run `q=` as the query.
`view=`, refresh, `literal` and paging kwargs
don't combine with the pair.

## A long answer exceeds the result budget

An answer returns whole up to the 24 kB transport cap. Over it you get
the head, an outline and a `next:` line naming the first chunk-range
call. There is no `more()` continuation — walk the stored report in
chunk ranges instead (`~N` one chunk, `~N..M` an inclusive range):

```python
get {"path": "perplexity-research/get", "id": "<slug>~0..3"}   # first chunk range
get {"path": "perplexity-research/get", "id": "<slug>~4..7"}   # next page
```

`view='body'` is read-only (`no_fetch`) but follows the same
complete-result budget:

```python
get {"path": "perplexity-reasoning/get", "id": "<slug>", "view": "body"}
```

Ask a focused question instead when you only need part of the answer.

## Bound what a get returns — `no_sources` / `max_bytes`

Perplexity ignores length instructions, and the `Sources:` URL list
alone can be bigger than the answer. Two arguments bound the
**returned** text only — the Sonar call, the cached row and its
citation meta are identical either way, so a later plain `get` still
shows everything:

```python
get {"path": "perplexity-research/get", "id": "<query>", "no_sources": true}
get {"path": "perplexity-reasoning/get", "id": "<query>", "max_bytes": 4096}
```

- `"no_sources": true` drops the trailing `Sources:` block from
  the returned text (the inline `[web:<id>]` markers stay — they still
  resolve). The URLs remain stored on the cached row — a plain `get`,
  a `~N` chunk read or `view='body'` still shows them.
- `"max_bytes": "<N>"` returns at most N bytes of the whole-body
  render: the head that fits, an `outline:` of the stored chunks, and
  a `next:` range-read call (`id='<slug>~<cut>..<last>'`) that returns
  the rest. Too-small values refuse with `next=` naming the range
  read rather than returning nothing.

The API reports no expected result size before the call, so there is
no pre-fetch estimate to warn on — these args and the chunk-range
reads above are the only size bounds available.

A long query no longer eats that budget itself: the `# <title>`
heading and the `_title_` search-hit label clip at 160 chars for
display (the stored title keeps the whole query), and a Next-tier
escalation hint echoes the query verbatim only while it is
hint-sized — past ~500 chars it shows `id='<same query>'`.

New refs mint `<60-char slug>-<sha8>` — the tail is a hash of the full
`model:query` key, so two queries that share a long lead-in now get
distinct slugs instead of colliding (rows minted before the change keep
their old slug; both resolve). A refusal now means a *genuine* same-slug
match — a different query already holds that exact slug:

```python
# BadInput: perplexity-research: '<query B>' slugs to '<slug>', which
# already holds a different report: '<query A>' (ref 123). Refusing …
```

Read the existing row with `get {"path": "perplexity-research/get", "id": "<slug>", "no_fetch": true}`,
or rephrase (or import under a distinct explicit `id=`).
Same-query refetches and re-imports publish a new version.
Query reads return the current answer. Earlier slugs
and ref IDs still resolve to their original snapshots.

## Pick the right kind
## Which model do I want — websearch, perplexity-reasoning, or perplexity-research?
## When to use which tier

- One fact, one URL would do → `websearch`.
- Needs reasoning across several sources, or a comparison → `perplexity-reasoning`.
- Multi-section report, broad landscape, deep dive → `perplexity-research`.

Switching kinds mid-investigation re-spends — see the cache-key
warning below.

## Avoid re-spending on the same query
## How do I not pay twice for Perplexity?
## The cache key includes the model — what does that mean?

Cache keys are `<model>:<query>`. The same `q=` under `websearch`,
`perplexity-reasoning`, and `perplexity-research` are three distinct cache
rows. Switching kinds on the same question issues a fresh paid call each time.

```python
get {"path": "websearch/get", "q": "post-quantum signature schemes"}  # cached as websearch:...
get {"path": "perplexity-reasoning/get", "q": "post-quantum signature schemes"}  # NEW paid call (perplexity-reasoning:...)
get {"path": "perplexity-research/get", "q": "post-quantum signature schemes"}  # NEW paid call (perplexity-research:...)
```

Pick the tier first, then call. If you must escalate, accept the
new spend — there is no upgrade path that reuses a cheaper row.

## Import a free Pro web-UI answer
## Paste a Perplexity answer I ran in the browser
## How do I cache a free web-UI result at $0?

Pro subscribers run answers free in the browser. Paste the result
to populate the same cache row a paid `get` would create:

```python
create {"path": "perplexity-research/put", "id": "landscape of post-quantum signature schemes", "text": "<paste the report markdown>", "mode": "import"}
```

`get {"path": "perplexity-research/get", "id": "landscape of post-quantum signature schemes"}`
then hits the cache for $0.

The `id=` you import under must match the query you later `get` —
trim only; comparison is otherwise verbatim. Re-importing changed text
under the same `id=` advances the query to the new snapshot. Imported
entries are pinned and carry `meta.source = 'imported'`. The cost trailer
reads `— imported` so you can tell them apart from API-fetched rows.

The pasted Markdown is split per heading / paragraph / list /
table / code fence, so `search {"t": "perplexity-research", "q": "..."}` returns
granular block handles, not the whole report.

## List recent calls under a kind
## See what's already cached for websearch / perplexity-reasoning / perplexity-research
## What have I asked Perplexity lately?

```python
get {"path": "perplexity-research/get"}  # same as id='/recent'
get {"path": "perplexity-research/get", "id": "/recent"}
```

Returns up to 20 refs newest-first with slug, title, provenance
(`imported` vs `fetched`), and date. Never calls the API — works
without `PERPLEXITY_API_KEY`.

## Force a fresh call
## Bypass the Perplexity cache for one query
## How do I re-run a stale answer?

```python
get {"path": "perplexity-reasoning/get", "q": "<query>", "refresh": true}
```

`perplexity-research`, `perplexity-reasoning` and `websearch` are
pinned by default. See `precis-cache` for the full
TTL table and the `CACHE:fresh` / `CACHE:stale` / `CACHE:pinned` axis.

## Bulk-import a directory of reports

```text
precis jobs import-perplexity ./reports/ --kind perplexity-research
precis jobs import-perplexity ./reports/ --kind perplexity-research --dry-run
precis jobs import-perplexity ./reports/ --query-from filename
```

Walks `*.md`, derives `id=` from the first H1 (or filename), and
calls `create {"path": "perplexity-research/put", "mode": "import"}` (or the tier's own kind) per file. `--dry-run` prints derived
queries without writing.

## When Perplexity fails

- `BadInput: <kind> requires a non-empty query` — empty `id=`.
- `BadInput: '<n>' is a bare number …` — a digits-only `id=`/`q=` looks
  like a misrouted ref-id; retrieve it as `get {"path": "gripe/get", "id": "gripe:<n>"}`, or
  pass `"literal": true` to search the number for real.
- `BadInput: <kind>: '<query>' slugs to '<slug>', which already holds a
  different report …` — a different query genuinely owns that slug;
  read the existing row with `"no_fetch": true` or rephrase.
- `BadInput: <kind> only supports mode='import' for put` — `<kind>/put` is
  scoped to imports.
- `BadInput: import requires text=` — empty body.
- `Upstream: PERPLEXITY_API_KEY not set` — raised only on cache-miss
  `get`. Imports, `/recent`, and cache hits work without a key.
- `Upstream: HTTP 401 / 429 / 5xx` — paid API path only.
- **A `perplexity-research` call that times out on your side** (the
  client gave up after about 5 min) can still complete and be cached on
  the server. Before calling again, run
  `get {"path": "perplexity-research/get", "id": "/recent"}`. If the query is listed,
  read that row by its slug, using the no-fetch form the listing's own
  hint shows. Calling again would pay for it twice.

## Required env

`PERPLEXITY_API_KEY` is required only for paid `get` cache misses.
Imports, `/recent`, and cache hits never need it.

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-literature-search-help]] — where the Perplexity tiers sit in a lit search
- [[precis-cache]] — TTLs, force-refresh, CACHE:* axis
- [[precis-math-help]] — facts and world data (Wolfram)
- [[precis-web-help]] — direct page fetch
- [[precis-markdown-help]] — block parser used by imports
