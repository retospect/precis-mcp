---
id: precis-web-help
family: tools
title: precis — fetch, bookmark, and search web pages
summary: URL fetching and bookmarking — readable article extraction, cache-backed, link preservation
answers:
  - how do I fetch and read a URL?
  - why did the same URL produce two different cache entries?
  - how do I search across pages I've already fetched?
  - how do I bookmark a fetched page with tags?
applies-to: web/get, search t="web", web/tag, web/link
tags: [external-sources]
kinds: [web]
status: active
---

# precis-web-help — fetch, bookmark, search web pages

`web` is the cache-backed URL kind. Pass a URL as `id=` (or `q=` to
search) and get the readable article body back. Cache key is the
canonical URL.

## Fetch a URL and read it
## Open a web page by URL
## I have a link — how do I read it?

```python
get {"path": "web/get", "id": "https://blog.langchain.com/agentic-rag/"}
get {"path": "web/get", "q": "https://blog.langchain.com/agentic-rag/"}  # q= also works
get {"path": "web/get", "id": "https://arxiv.org/abs/2207.09327"}
```

Returns the article body as markdown — chrome (nav, sidebar, footer,
ads) is stripped. Links preserved as `[text](url)`; images dropped.
Footer carries source URL and fetch date for attribution. First call
fetches and caches; subsequent calls hit the cache.

A cached page also answers to its `wb<N>` record handle (the `cite as`
line on any read) — `get {"path": "web/get", "id": "wb<N>"}` re-reads the stored row for
free, `view='links'` and `extent=` show its inbound mentions, and a
`wb<N>~<ord>` selector reads one stored chunk.

Extraction needs `trafilatura`, a core dependency — it ships with every
install. If it's somehow missing (broken venv) the call fails with an
actionable `[error:Unsupported] trafilatura is not installed` whose
`next:` line is a reinstall command (contact the admin).

If extraction yields nothing the body is a stub
(`(no readable content extracted from URL — page may require JS,
login, or have non-article shape)`); the cache row is still written.

## The URL is a PDF, not a page
## Fetch a report published as a PDF

```python
get {"path": "web/get", "id": "https://example.org/reports/natcat-2025.pdf"}
```

When the response is `application/pdf` — or the bytes carry `%PDF`
magic despite a lying content-type — the text is extracted with
PyMuPDF (the same path paper ingest falls back to) instead of
trafilatura, and cached like a page. The title comes from the PDF's
own metadata.

Two PDF cases stay stubs/refusals:

- **Scanned / image-only PDF** (no text layer): the body caches a
  `(scanned/image-only PDF …)` note naming the OCR-capable ingest
  door — `create {"path": "paper/put", "title": "…"}` then
  `create {"path": "paper/put", "id": "<slug>", "pdf_url": "<url>"}`.
- **Unparseable bytes**: the call refuses with `Upstream` and the
  same ingest-door `next:`.

PyMuPDF is a `paper` extra; on a deployment without it the call
fails `[error:Unsupported]` with a
`pip install 'precis-mcp[paper]'` next.

## The URL is a source repository
## Fetch a GitHub or GitLab repo
## How do I read a repo's LICENSE or pyproject?

```python
get {"path": "web/get", "id": "https://github.com/ur-whitelab/MDCrow"}
get {"path": "web/get", "id": "https://github.com/ur-whitelab/MDCrow", "view": "tree"}
get {"path": "web/get", "id": "web:<id>~LICENSE"}       # one file
get {"path": "web/get", "id": "<slug>~pyproject.toml"}  # same, addressed by slug
```

A repo-root URL takes the archive path, not the page path: precis
resolves the head commit through the forge API, streams the
`.tar.gz` (bounded — over ~25 MiB compressed refuses rather than
holding a truncated tree), and holds the audit files as chunks:
licences, READMEs, packaging/environment manifests (`pyproject.toml`,
`setup.*`, `requirements*.txt`, `environment*.yml`, `package.json`,
`Cargo.toml`, `go.mod`, …) and `CITATION.cff`. `view='tree'` lists
every path with its size; `web:<id>~<path>` reads one held file
(case-insensitive). The resolved commit sha is in the ref title and
cache meta (`commit_sha`). Pin a revision with
`id="<repo-url>?ref=<sha|branch|tag>"` — each pin caches separately.

Archive over the cap? Fetch single files by their raw URLs instead.

## What does a web id look like?
## URL canonicalisation rules
## How are URLs normalised before caching?

A web id is the canonical form of an http(s) URL. The cache key is
derived by:

- Lowercasing scheme and host.
- Dropping default ports (`:80`, `:443`).
- Stripping tracking params (`utm_*`, `fbclid`, `gclid`, `mc_cid`, …).
- Removing trailing `/` (except the bare root).
- Dropping `#fragment` — **except on SPA hosts** (see next section).

After canonicalisation the URL is the id and the slug. The same page
served from `HTTPS://Example.COM/x?utm_source=tw` and
`https://example.com/x` is one cache row.

A surviving query string is part of the identity: `…/api?ids=A` and
`…/api?ids=B` are different pages, so a query-bearing URL slugs with a
`-q-<hash>` tail and each distinct query keeps its own row.

## Why did the same URL produce different cache entries?
## What happens to #fragments and tracking params?
## Per-host fragment handling — the SPA gotcha

Fragments (`#anchor`) are dropped on most hosts but **preserved on
known SPA hosts** where the fragment is part of the route:

- `arxiv.org`
- `github.com`, `gist.github.com`
- `notion.so`

Consequence: on `example.com`, `…/page#a` and `…/page#b` collapse to
one cache entry (`…/page`). On `github.com`, `…/repo#readme` and
`…/repo#issues` are **two different cache entries**. If you fetched
the same URL twice and got different bodies, check whether the host
is in the SPA list and whether your URLs differ only by `#fragment`.

Tracking params (`utm_*`, `fbclid`, …) are always stripped. A URL
with and without `?utm_source=x` is always the same cache entry.

## Search across fetched pages
## Find a previously-cached page by content
## Where did I read about X?

```python
search {"t": "web", "q": "retrieval-augmented generation"}
search {"t": "web", "q": "dopamine D1 D2", "page_size": 20}
search {"t": "web", "q": "RAG retrieval augmented generation", "page_size": 10}
```

Over the bodies of pages already in the cache — search mechanics in
`precis-search-help`. Each hit row carries a chunk **handle** — paste
it straight into `web/get` to drill in. Only fetched pages are searchable
— `search` does not crawl.

## Search across web pages and other kinds
## Cross-kind search including web
## Find something across papers and bookmarked pages

```python
search {"q": "Z-scheme photocatalysis"}  # all kinds
search {"calls": [{"t": "paper", "q": "retrieval augmentation"}, {"t": "web", "q": "retrieval augmentation"}]}
```

Each hit is tagged with its source kind.

## Bookmark a page with tags
## Mark a cached page as topic:X
## Annotate a fetched URL

```python
get {"path": "web/get", "id": "https://example.com/article"}  # fetch to populate cache

create {"path": "web/tag", "id": "https://example.com/article", "add": ["bookmark", "topic:rag", "read-later"]}

create {"path": "web/tag", "id": "https://example.com/article", "remove": ["read-later"]}
```

Closed-prefix axes for web: `CACHE:` only. Open tags
(`bookmark`, `topic:x`, ...) always allowed.

## Cross-link a page to a memory, paper, or todo
## Tie a bookmarked URL to something else in the corpus
## Connect a web page to other refs

```python
create {"path": "memory/put", "text": "Need this for the RAG review"}
# → memory ref id=42

create {"path": "web/link", "id": "https://example.com/article", "target": "memory:42"}  # rel defaults to related-to

create {"path": "web/link", "id": "https://example.com/article", "target": "pa5", "rel": "cites"}

create {"path": "web/link", "id": "https://example.com/article", "target": "todo:158", "rel": "supports"}

create {"path": "web/link", "id": "https://example.com/article", "target": "memory:42", "mode": "remove"}
```

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-search-help]] — search mechanics
- [[precis-tags]] — axis vocabulary
- [[precis-relations]] — link relation slugs
- [[precis-memory-help]] — capturing why you kept a page
