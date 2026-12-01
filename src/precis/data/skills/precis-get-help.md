---
id: precis-get-help
family: core
title: precis — the get verb (read or compute)
summary: the get verb — read existing refs by id, or compute fresh results via q=
answers:
  - how do I browse a kind's listing when I don't have a slug yet?
  - what does slug~N mean when addressing a chunk range?
  - what's the difference between id='slug/view' and passing view= directly?
  - how do I address a paper by DOI instead of slug?
applies-to: get (every kind that supports it)
tags: orientation, verbs, addressing
status: active
---

# precis-get-help — read a ref or compute a value

`get` is the read verb. Two shapes under one call:

- **Read** — fetch an existing ref by its **handle** (`<2-char type
  code><decimal id>`, e.g. `pa5` a paper, `me47` a memory) — the canonical
  address shown in search/get output, copy it straight back **including the
  2-char prefix** (never strip it: `pa5`, not `5`). A bare number is **not** a
  paper address — `get(kind='paper', id=5)` is read as a cite_key and fails;
  use its `pa5` handle.
- **Compute** — pass `q=` (or `id=` for some kinds) and the handler
  computes a fresh result. Used by `calc`, `time`, `math`, `web`, `youtube`,
  `perplexity-research`, `perplexity-reasoning`, `websearch`.

```python
get(id="pa5")  # read by handle (prefix infers kind)
get(kind="paper", id="pa5", view="abstract")  # read + view ('abstract' is a paper/patent view)
get(kind="math", q="population of Ireland")  # compute
```

## What knobs does get have?
## Quick reference for get arguments
## How do I call get?

| Arg | Type | Meaning |
|---|---|---|
| `kind` | str | Optional when `id=` self-identifies (handle, bare ref id, slug, DOI, `kind:id`); otherwise required. Which kind to read from. |
| `id` | str | Identifier — the **handle** (`<2-char code><id>`, e.g. `pa5`, `me47`) is canonical; copy it with its prefix. Papers also accept a DOI (`id='10.x/y'`). Some kinds accept `id` *or* `q`. |
| `view` | str | Display variant. Kind-specific (`'abstract'`, `'toc'`, `'bibtex'`, `'cite/bib'`, …). A fisheye-ladder label here (`view='fisheye+1hop'`) is the deprecated spelling of `extent=`; `full=` is the deprecated spelling of `extent='verbatim'` — both still route and announce the read on `interpreted:`. |
| `q` | str | Free-text query for compute-style kinds. |
| `extent` | str | The fisheye ladder's rung on any kind — `fisheye`, `fisheye+1hop`, `fisheye+2hop`, optionally `+recall` (up to 8 nearest same-kind + finding refs by embedding, inside the focus's `SPACE:` when it has one — no `SPACE:` tag recalls unrestricted; a ring `space=` filter overrides) — the node with its neighborhood (`precis-fisheye-help`). |
| `args` | dict | Typed extras for views that need them. An unknown key fails the call with `BadInput` listing the kind's accepted keys; reserved keys (`kind`, `id`, `view`, `q`) are rejected. |

Most kinds list their views in `precis-<kind>-help`. For `websearch`,
open `precis-perplexity-help`. The `cfp`, `email`, `make`, `route`,
`schema`, `semanticscholar`, and `skill` kinds have no dedicated kind
help skill.
Use `search(kind='skill', q='<kind>')` to find related help or read the
`options=` of an unknown-view refusal for that kind's supported views.

Batch numeric-ref reads accept up to 300 IDs with `view='list'` (handle, title and tag chips)
or `view='ids'` (bare handles). Both return one line per distinct ID in caller
order; missing, deleted or other-kind rows get a one-line status. Other batch
views keep the 50-ID cap. `view='titles'` returns each title whole, never cut like the summary or `view='list'` — use it for title-drift checks. Output pages under ~20 KB: unread ids come back as the `next:` call. `args={'tag_prefixes': 'thread,fix'}` overrides list chips.

An `id` list may mix self-identifying handles from different kinds. Mixed
batches resolve each address independently in caller order and render a scalar
read per address; the mixed path caps at 300 IDs whatever the view. Shared
options must be valid for every resolved kind. Same-kind lists keep their
native batch views and limits.

## Read a batch of bodies

An ID list acknowledges a larger reply and skips the optional context cap.
Batch body pages use the explicit-read cap (24 KiB by default), with room
reserved for the header and the `next:` call. Follow that call to read the
remaining IDs.

For a larger page, pass a positive byte count up to 1 MiB (1,048,576 bytes).

```python
get(kind='memory', id=['me47', 'me48'], view='body', args={'max_bytes': 65536})
```

Every row requires an explicit `kind`. Batch rows require a nonempty ID
list and omit `q`, `reason`, `extent` and deprecated `full=True`.
Memory, gripe and job batches take whole-reference IDs. Memory also
accepts a bracketed list string.

| Kind | ID shape | View |
|---|---|---|
| `memory` | Batch | `body`, `smells`, `links`, `index` |
| `gripe` | Batch | `body`, `full` |
| `job` | Batch | `full`, `result`, `transcript`, `run-files`, `geometry` |
| `md` | Batch | omitted, `outline`, `source` |
| `part` | Batch | omitted, `brief`, `categories`, `facts`, `footprint`, `pinmap` |
| `skill` | Batch | omitted, `full`, `toc`, `rulings` |
| `websearch`, `perplexity-reasoning`, `perplexity-research` | One whole answer by query or cached ID | omitted, `body` for a cached answer |

For the three answer kinds, pass the query as `id` or use `q` alone with
the view omitted. Their own whole-answer budget applies. The 1 MiB
ceiling applies to batch pages. Batch `next:` calls carry the same bound.
Batch `extent=` reads page at the default explicit cap.

## Render a ref with its neighbourhood and recall

For a newly written or edited memory, check
`get(kind='memory', id=N, view='processing')` **before testing recall**.
It reports current-revision keywords, body and title/hook embeddings under the
active embedder, summaries and applicable categorization, with outstanding age
and recorded failure guidance. Claims alone cannot prove that work is running;
the view reports the coarser `pending` state when necessary. See
`precis-memory-help` for eligibility and categorization freshness limits.

`extent=` (every kind) selects the fisheye ladder's rung — `fisheye`,
`fisheye+1hop`, `fisheye+2hop`, optionally `+recall` (adds up to 8
nearest same-kind + finding refs by embedding — inside the focus's
`SPACE:` when it has one; no `SPACE:` tag recalls unrestricted) —
rendering the node with its neighbourhood
(get(kind='skill', id='precis-fisheye-help')).

## Read a host-gated kind

Some kinds are host-gated: `NotFound` with `routes through the <role>
node` means the kind exists but this process lacks its provider —
retry from a host that has it; it is not a missing kind. The label is
the serving node's role, not its hostname.

## Read a draft by its owning project

`project=` (draft only) looks up by owning project todo instead of id=.

## Pass typed extras to a view
## Some views need more than a slug and a name
## How do I supply structured arguments?

```python
get(kind="python", view="callgraph", args={"entry": "pkg.mod:func", "depth": 3})

get(
    kind="python",
    view="runtrace",
    args={"entry": "pkg.mod:main", "argv": ["--flag", "value"], "timeout": 10},
)
```

Reserved keys (`kind`, `id`, `view`, `q`) inside `args=` raise
`BadInput` — pass them as explicit kwargs.

## Read a memory's recent log, a window, or one full event

```python
get(kind='memory', id='me73', view='log')
get(kind='memory', id='me73', view='log', args={'limit': 10, 'offset': 10})
get(kind='memory', id='me73', view='log', args={'event_id': 123})
```

Memory logs list newest first, with bounded one-line previews and a
shown/total header. `limit` defaults to 50 and caps positive integers at
100; the byte budget may shorten a page. `offset` skips recent events;
follow the footer's next call for the next window. Use the `event_id`
printed on a line to read its complete payload. An oversized full event
marks its cut and supplies an `event_id`/`payload_offset` continuation;
here payload_offset counts JSON payload characters. Paper and finding
logs remain oldest first
with clipped value previews. Details: `precis-memory-help`.

## List only the neighbours of one kind
## Which pathways / structures / gripes are linked to this quest or todo?

```python
get(kind="quest", id=164903, view="links", args={"of_kind": "pathway"})
```

`of_kind` keeps only links whose other endpoint is a ref of that kind, in
both directions. It works on the numeric-id kinds (quest, todo, gripe,
finding, memory, …) and on paper and draft's `view='links'`; plan, pres,
patent, pcb, structure, make, cad and se do not accept it yet and reject
the key.

## Browse what's in a kind without knowing any id
## List the default page for a kind
## What if I don't have a slug yet?

```python
get(kind="skill")  # every active skill — discovery starts here
get(kind="paper")  # recent papers (one page)
get(kind="patent")  # recent patents
get(kind="memory")  # recent memories
```

Default pages return a slice of recent refs. On a large corpus this is
not "all of them" — use `search` for content-driven discovery.

## Filter a listing by kind-specific view
## How do I list only open todos / recent cards / upcoming recurrings?
## What's the `/<filter>` shape in id=?

```python
search(kind="todo", view="active")  # open + doing + blocked (id='/open' is a deprecated alias)
search(kind="todo", view="doing")  # by literal STATUS
search(kind="todo", view="done")
get(kind="gripe", id="/wontfix")  # STATUS:wontfix retrospect view
get(kind="memory", id="/sticky")  # sticky:thread ∪ sticky:global
search(kind="todo", view="roots")  # recurring schedules panel (cron/at, last tick)
get(kind="<any>", id="/recent")  # universal — most-recent-N
```

`id='/<filter>'` is a kind-specific virtual selector. `recent` works
on every numeric-ref kind. Other filters are per-kind — see the
relevant `precis-<kind>-help` for the full list (an unknown filter
errors with the supported set as `options`).

## Refine a broad listing
## What if there are more refs than fit in one result?

```python
search(kind="paper", q="perovskite tandem stability", page_size=10)
```

Search returns a bounded top-N set. Add distinctive terms or use
`exclude=[…]` to hand-skip known slugs; there is no continuation page.

## Address a chunk or sub-range inside a ref
## Read just chunk 38, or chunks 38..42
## What does slug~N mean?

```python
get(id="pc38")  # one chunk by handle (prefix infers kind)
get(kind="paper", id="<slug>~38..42")  # chunk range (ranges keep the slug form)
get(kind="paper", id="<slug>", view="toc")
get(kind="paper", id="<slug>~38..42", view="toc")  # sub-TOC of a range
```

A single chunk is addressed by its handle `pc<chunk_id>` (e.g. `pc38`) — what
search and TOC output now show. Ranges stay `slug~A..B`. The grammar is
shared across TOC-capable kinds — see `precis-overview` and
`precis-addressing-help`.

## Pick a view by path or by kwarg
## slug/view and view= are equivalent
## What's the difference between id='slug/abstract' and view='abstract'?

```python
get(kind="paper", id="wang2020state/abstract")
get(kind="paper", id="wang2020state", view="abstract")  # equivalent
get(kind="paper", id="wang2020state/cite/bib")  # nested view path
```

Exception: bare-DOI ids don't take a view path (DOI suffixes contain
`/`). Use the kwarg:

```python
get(kind="paper", id="10.1038/nature10352", view="toc")
```

## Address a paper by DOI instead of slug
## I have a DOI, not a slug
## Skip the slug lookup when I already know the identifier

```python
get(kind="paper", id="10.1038/nature10352", view="bibtex")
```

The DOI resolves to the held paper. A named view answers `not held`
when the DOI is absent. Use `view="lookup"` to check availability.

<!-- write -->
A viewless `get` on an unheld DOI queues bounded ingestion. Retry the
original read once the paper is held. See [[precis-paper-help]] for the
queue limits and acquisition options.

```python
get(kind="paper", id="10.1038/nature10352")
```
<!-- /write -->

## Compute a fresh answer instead of reading a ref
## Use get as a calculator or fact lookup
## When do I pass q= instead of id=?

```python
get(kind="calc", q="42 * 365")  # local arithmetic, free
get(kind="math", q="speed of light in km/h")  # Wolfram, paid
get(kind="time", q="in 3 hours", args={"to": "Asia/Tokyo"})  # clock + zone convert, free
get(kind="web", q="https://example.com/page")  # fetch + extract a URL
get(kind="youtube", q="dQw4w9WgXcQ")  # transcript
```

Results cache durably per kind. See `precis-cache` for TTLs and the
cost trailer.

## Find text inside one ref
## Grep one ref instead of reading all of it
## How do I locate a passage inside a ref I already have?

```python
get(kind="memory", id=483106, q="plaza packing")  # passages + context
get(kind="paper", id="<slug>", q="NOx", args={"context": 5})
get(kind="markdown", id="notes", q="re:TODO|FIXME")  # bounded regex
```

`q=` on a concrete `id=` is find-in-ref on every text-bearing kind
(memory, todo, gripe, quest, finding, job, draft, paper, cfp, datasheet,
markdown, plaintext, tex, md, skill): it returns only the matching
lines, each with ~3 lines of context, the chunk/selector handle
(`pc<N>`, `gc<N>`, `dc<N>`, `me<id>~ord`, `alias/file~slug`) and the
line number — plus a match count, or `no match` when nothing hits.
Literal `q` is case-insensitive text; `q='re:<pattern>'` is a bounded
regex (no backrefs or nested quantifiers). A multi-word literal `q`
that hits nothing at all gets one term-wise rescan before `no match`
is declared — a line holding every term counts as a hit, so a caller
that reorders the ref's own words still lands (`re:` q's are exempt,
and terms scattered across different lines stay a miss). The headline
says which scan produced it: a rescanned hit reads `N matches in M
chunks — term-wise (the literal phrase is absent)`; a total miss reads
`no match — scanned N chunks (literal phrase and term-wise)`.
`args={'context': N}` widens
the window (≤25). `~SEL` on the id scopes the find (draft `~dc<N>`,
file `~<block>` / `~L42-58`, paper `~A..B`). A get returns the body whole up to
24 kB — `kind='skill'` excepted: a default whole-skill read over ~6 kB serves the
section index (one row per H2 with its `~N` handle) and `extent='verbatim'` keeps the body
reachable (`full=true` is the deprecated spelling); `extent='verbatim'` plus `q=` on a skill
returns the matching passages (`args={'context': N}` honoured). Over that cap a body returns the head that fits plus an outline and the targeted `next:`/`rest:` call for
the remainder. A `~` selector (`slug~N`, `me<id>~<section>`) reads its part
in full up to the same cap. `q=` does not combine with `view=`, a list
(`id='/recent'`, `id=[…]`) or a missing `id` — and a kind that can't
honour `q` refuses it; it is never silently ignored. On the
query-addressed cache kinds (`web`, `youtube`, `wikipedia`, `websearch`,
`perplexity-reasoning`, `perplexity-research`) the same pair works when
`id=` resolves a **stored row** — a cached ref's own free find, never a
new upstream call. An unresolved `id=` + `q=` is refused as ambiguous.
An explicitly blank `id=` lists recent cached refs (gr772063). To rank refs by
content instead, use `search(kind=…, q=…)`.

## Find the help skill for a specific kind
## Where do I read about kind X?

```python
search(kind="skill", q="<kind>")
```

`paper` → `precis-paper-help` (views, DOI shortcuts, selectors).
`patent` → `precis-patent-help` (OPS, `view='biblio'` / `'claims'`).
`python` → `precis-python-help` (callgraph, runtrace, `args=`).
`markdown` / `plaintext` / `tex` → `precis-files-help` (file address
grammar).

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-search-help]] — the discovery verb
- [[precis-edit-help]] — region edits
- [[precis-files-help]] — file-backed address grammar
- [[precis-cache]] — paid-tool caching, TTLs
- [[precis-finding-help]] — chasing un-ingested DOIs
