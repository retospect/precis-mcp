---
id: precis-wikipedia-help
family: tools
title: precis — on-demand Wikipedia lookup
summary: Resolve a query to the best Wikipedia article and fetch its plain-text extract — cache-backed, fenced out of default search
answers:
  - how do I look up a topic on Wikipedia?
  - why doesn't my fetched Wikipedia article show up in cross-kind search by default?
  - how do I fetch a Wikipedia article in a language other than English?
applies-to: get/search/tag/link (kind='wikipedia')
tags: [external-sources]
kinds: [wikipedia]
status: active
---

# precis-wikipedia-help — on-demand Wikipedia lookup

`wikipedia` is the **on-demand** encyclopedic kind. It is the deliberate
alternative to bulk-embedding a Wikipedia dump (~30M chunks, ~200 GB
resident HNSW, a permanent precision tax on every search). Instead, you
fetch exactly the article you need, when you need it.

A `get {"path": "wikipedia/get", "id": "<query>"}`:

1. runs the MediaWiki **search** API (CirrusSearch/Elasticsearch) to
   resolve your query to the single best-matching article, then
2. fetches that article's **plain-text extract** (clean prose, no
   wikitext markup) and caches it 7 days.

The body is block-split + embedded by the standard pipeline, so
`search {"t": "wikipedia", "q": "<q>"}` lands hits inside articles you've
already pulled. No API key; free (bandwidth only); always current.

## Look up a topic / definition
## What is X — fetch the Wikipedia article
## Resolve a query to one article

```python
get {"path": "wikipedia/get", "id": "CRISPR gene editing"}
get {"path": "wikipedia/get", "q": "attention mechanism transformer"}  # q= also works
get {"path": "wikipedia/get", "id": "Claude Shannon"}
```

You pass a **query**, not an exact title — CirrusSearch picks the
article (`"attention mechanism transformer"` → *Transformer (deep
learning)*). The ref title is the resolved article name; the response
footer carries the canonical article URL. The cache key is your
lower-cased, whitespace-collapsed query, so `"CRISPR Gene Editing"` and
`"crispr   gene editing"` share one row.

No match → a stub body naming the query (the cache row is still
written). Long articles are capped at 60 KB with a `[…truncated]`
marker.

## Other languages

```python
# default is en.wikipedia.org; override per-process via env:
#   PRECIS_WIKIPEDIA_LANG=de
```

## The `ORIGIN:wikipedia` fence — why wiki hits don't show up by default
## Why isn't my Wikipedia article in cross-kind search?

Every `wikipedia` ref is auto-stamped with the closed-vocab provenance
tag **`ORIGIN:wikipedia`**, and that tag is **fenced out of default and
cross-kind search** — the same mechanism that hides `DREAM:speculative`
inspirations. This is the whole point of on-demand fetching: tertiary
encyclopedic prose never competes with your curated paper library for
top-k slots.

The fence **lifts** in exactly two cases:

```python
search {"t": "wikipedia", "q": "soft attention weights"}  # explicit scope → wiki hits
search {"q": "soft attention", "tags": ["ORIGIN:wikipedia"]}  # explicit opt-in → wiki included
```

By contrast these **exclude** Wikipedia content:

```python
search {"q": "soft attention weights"}  # default → fenced
search {"q": "soft attention weights"}  # cross-kind fan → fenced
search {"t": "paper,wikipedia", "q": "..."}  # multi-kind incl. wikipedia → fenced*
```

\* a multi-kind fan that *names* `wikipedia` still fences unless you also
pass `tags=['ORIGIN:wikipedia']`; use `t="wikipedia"` alone to browse
the wiki corpus.

You cannot un-stamp the fence tag on this kind — `create {"path": "wikipedia/tag", "id": "<id>", "remove": ["ORIGIN:wikipedia"]}`
is ignored. It is provenance, not a user label.

## Search across fetched articles

```python
search {"t": "wikipedia", "q": "retrieval augmented generation"}
search {"t": "wikipedia", "q": "dopamine receptor", "page_size": 20}
```

Over the bodies of articles already in the cache — search mechanics in
`precis-search-help`. Each hit row carries the universal chunk
**handle** — paste it straight into `get` to drill in. `search` does
not crawl — only fetched articles are searchable. To pull a *new*
article, use `get` (which runs the live search + extract).

## Keep / annotate an article

```python
get {"path": "wikipedia/get", "id": "Photosynthesis"}  # populate cache first

create {"path": "wikipedia/tag", "id": "photosynthesis", "add": ["bookmark", "topic:co2"]}
```

Open tags (`bookmark`, `topic:x`, …) and `CACHE:` always allowed. The
`ORIGIN:wikipedia` stamp is automatic and survives re-fetches.

## Cross-link an article to a paper / memory / todo

```python
create {"path": "wikipedia/link", "id": "photosynthesis", "target": "pa5", "rel": "related-to"}

create {"path": "wikipedia/link", "id": "photosynthesis", "target": "memory:42"}  # rel defaults to related-to
```

Use Wikipedia as a **grounding / definition layer** the curated corpus
can point at — not as a citation. Cite the primary source, not this
fetch (text is CC BY-SA, a tertiary summary).

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-web-help]] — arbitrary URL fetch (web/get)
- [[precis-search-help]] — search mechanics, fencing
- [[precis-tags]] — axis vocabulary (ORIGIN, …)
