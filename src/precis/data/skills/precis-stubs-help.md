---
id: precis-stubs-help
family: paper
title: precis — papers we still need to get
summary: paper acquisition backlog — stub list, fetch state, reason each is waiting
answers:
  - how do I see the papers we still need to fetch PDFs for?
  - how do I find just the DOI stubs nobody has tried fetching yet?
  - how do I add a missing paper to the acquisition backlog?
  - why did a stub disappear from the backlog without a PDF landing?
  - how do I find papers on a topic we don't already have?
  - how do I exclude a draft's cites from a discovery search?
applies-to: search {"t": "paper"} with view "stubs" or "chase-queue" and exclude, semanticscholar/get, paper/put
status: active
tags: external-sources, workflow
kinds: paper, semanticscholar
---

# precis-stubs-help — papers we still need to get

A *stub* is a paper the corpus knows about by identifier (DOI / arXiv
/ S2) but doesn't hold the PDF for yet. Stubs are the backlog of
papers still to acquire — surface them, see why each is waiting, and
add new ones.

## List the papers we still need to get
## What papers are missing PDFs?
## Show the acquisition backlog

```python
search {"t": "paper", "view": "stubs"}
search {"t": "paper", "view": "stubs", "page_size": 50}  # default 25
```

Each row shows the ref id, the best external identifier, the cite key,
and a one-line state (`awaiting fetch`, `no OA version available`,
`PDF downloaded; awaiting watcher ingest`, …), with `prio N (name)`
appended once the `stub_rank` pass has scored it (1=hottest..10=coldest —
relevant-first, the same ladder spelling the todo/quest reads render:
`prio 3 (high)`, off-ladder numbers bare; unranked stubs carry no `prio`
suffix and sort last). A prio the ranker did not set says who did —
`prio 1 (urgent)  · set by acquire` marks an explicit request the ranker
leaves untouched, so an `off`-labeled stub up front reads as pinned, not
mis-ranked. Within each priority step, higher stored score percentiles
come first, followed by stubs without a score. Ties use oldest request
first. `q=` narrows by metadata match
(stub title / cite_key / identifier — stubs have no body to search);
`"exhausted": true` narrows to the fetch-exhausted ones — still
retrying after a publisher 403 or cooled as no-OA, the stubs only a human can still get; with `page_size=50` the
top of that list is the hand-fetch queue, in prio/score order;
`since` / `until` bound when the stub was requested;
`"uncited": "<draft>"` / `"cited": "<draft>"` /
`"hubbed": "<hubbed>"` filter by cite facets as on a plain search.

```python
search {"t": "paper", "view": "stubs", "exhausted": true, "page_size": 50}
```

```python
search {"t": "paper", "view": "stubs", "q": "nitrate reduction", "since": "2026-01-01"}
search {"t": "paper", "view": "stubs", "uncited": "dr348633"}
```

Stubs scoring in the uncertain middle of the ranking additionally carry
a one-time LLM triage label — `· core|adjacent|explore|off` on the
state line, with its one-line reason below. The label nudges `prio`
(core hotter, explore/off colder) on every re-rank; explicit signals
(a dream/quest acquisition request, a cite-cold pin) always win over
it. Query labeled stubs directly: `refs.meta->>'llm_label'` (reason in
`llm_reason`, decision metadata in `llm_band`).

## What should I go find a PDF for right now?
## Just the DOI stubs nobody has tried fetching yet

```python
search {"t": "paper", "view": "chase-queue"}
search {"t": "paper", "view": "chase-queue", "page_size": 50}  # default 25
```

A tighter slice of the same backlog: DOI-only (the identifier kind the
`fetch_oa` cascade covers most reliably), `prio`-first same as
`view='stubs'`, ties falling to never-tried-first rather than
oldest-request-first. Use `view='stubs'` for the full backlog (every id
kind); use `view='chase-queue'` when you want the next thing worth
chasing down manually.

`fetch_oa` also watches its own fuel: when the OpenAlex content-credit
balance drops below the low-water mark it raises
`fetch_oa:openalex_balance/openalex-content-credits-low` (warn) — the
cascade stalls on credits, not on backlog shape.

## Papers the owner wants fetched by hand

When auto-fetch honestly gives up on a stub — an acquisition-mode
finding (`wants=`) goes `STATUS:dead_chain(reason=unacquirable)` after
every linked stub stays fetch-exhausted past the grace window — the
chase worker files a `Fetch by hand: …` todo on the owner's queue,
tagged `want-paper` + `waiting-for:<owner>` and linked to the finding
and its unacquired stubs. List the whole hand-fetch class with one
search (convention: `precis-user-queue-help`):

```python
search {"t": "todo", "tags": ["want-paper"], "status": "open"}
```

The stub itself is untouched by the give-up — it stays in this backlog
(`fetch_oa` keeps a monthly retry forever); the todo is the human's
reminder that the claim is waiting on a manual download.

## See just the papers a dream decided to chase

```python
search {"tags": ["DREAM:acquire"]}
```

`view='stubs'` is the whole backlog (chase-worker stubs included);
the `DREAM:acquire` tag marks only the ones a dream explicitly wanted.
`search {"t": "paper", "tags": ["DREAM:acquire"]}` alone also works
(single-kind paper search has a tags-only, recency-ordered path);
the cross-kind form above is only needed when the tag might also be
set on a non-paper kind.

## Open a stub to see where it came up

```python
get {"path": "paper/get", "id": "pa<N>"}  # handle from the mint reply
```

A stub has no body yet. `get` shows its metadata and inbound links —
the finding or paper that cited it lives on the other end of a
`related-to` link.

## Add a paper to the backlog
## Queue a missing paper for fetch
## Request a paper the library doesn't have

```python
create {"path": "paper/put", "doi": "10.1038/nature10352"}  # best — resolvable id
create {"path": "paper/put", "title": "…", "arxiv": "2401.00001"}  # or an arXiv id
create {"path": "paper/put", "identifier": "s2:<id>"}  # or a Semantic Scholar id
create {"path": "paper/put", "identifier": "pubmed:<pmid>"}  # or a PubMed id
create {"path": "paper/put", "identifier": "pmcid:PMC11089570"}  # or a PMC id
create {"path": "paper/put", "title": "Some Paper With No DOI Yet"}  # title-only backlog stub
create {"path": "paper/put", "doi": ["10.1038/nature10352", "10.1126/…"]}  # bulk: one ingest job per DOI
```

`create {"path": "paper/put"}` mints a **stub only** — it requests the paper
into this backlog; it never writes a body (paper bodies are
import-only, via `.acatome` ingest). Idempotent: a paper already held
or already wanted is a no-op. An identifier already held by a paper whose
stored title shares nothing with the `title=` you pass (both ≥4 content
words) is refused as an identifier/title conflict naming `pa<N>` — the
stub is not minted and the held row is left for repair; check
`get {"path": "paper/get", "id": "pa<N>"}`. Placeholder or sparse titles never trip it.

A **DOI / arXiv / S2 / PubMed / PMC id is strongly preferred** — the stub carries the
id, and an explicit `paper/put` jumps the fetch queue: the stub is pinned to
the front (`prio=1`) so `fetch_oa` tries it on its very next pass —
re-requesting a still-pending stub re-pins it, including one
immediate retry for a stub deep in fetch backoff — an explicit ask
re-arms that retry however recent the last attempt. If the identifier's
resolved title corroborates a held paper, acquire can fold the stub into
that paper and return its handle without queueing another fetch.
(Auto-discovered stubs — citation chase, watched feeds, quest
lit-fetch — instead wait their ranked turn, and their re-requests
stay under the 24 h re-stamp guard.) A fetch pass whose legs were
refused by our own limiter or a provider's breaker
(`rate_limited`/`circuit_open`/`provider_wait`) doesn't count toward
the fetch backoff — only real provider answers do. An identifier no resolver knows — S2, plus Crossref/DataCite/JaLC for
a DOI — is rejected up front (pass
`verify=False` to force a known-real preprint S2 hasn't indexed). A **title-only** stub
just parks in the backlog until someone supplies an identifier — no
auto-fetch. Optional: `year=` (disambiguates the cite key) and
`reason=` (why it's wanted). A `doi=[...]` list instead queues one
`paper_ingest` job per DOI — the resolver verify runs in the job, not
on the call (`precis-paper-help`).

## Don't know the identifier? Find it first

A stub is only auto-fetched when it carries a resolvable id, so find
the DOI before you request. Walk a held paper's citation graph or
search by topic on Semantic Scholar — each hit carries a DOI to stub:

```python
get {"path": "semanticscholar/get", "id": "refs:<held-doi>"}  # papers it cites
get {"path": "semanticscholar/get", "id": "cites:<held-doi>"}  # papers citing it
get {"path": "semanticscholar/get", "id": "<title or topic>"}  # search → ranked hits + DOIs
search {"t": "semanticscholar", "q": "<title or topic>"}  # re-query rows already cached above — no live S2 call
```

A free-text `search {"t": "semanticscholar"}` never calls S2 — it's a
lexical/semantic re-query over whatever `get` has already fetched and
cached, so a topic never `get`-searched before returns nothing. An
identifier-shaped query (a DOI or arXiv id) is the exception: it is a
paper lookup, reusing a cached one or fetching live like `get`.
`reach=` (patent/EDGAR's local-vs-remote knob) has no effect here — it's
silently swallowed like any unhonoured kwarg — so free-text
`search` is the local-cache-only leg; `get` reaches S2 live for any query.

The full title/byline/abstract → verified-publication ladder (when a
plain S2 search misses or false-positives) is
[[precis-identify-publication-help]].

## What don't we have yet, on this topic?

A plain topic search **always** diffs its hits against the held corpus
(DOI → arXiv id → normalized title) and flags every one —
`held: pa123` (a body is on file), `stub: pa456` (known, no PDF yet), or
`NEW` (nothing in the corpus matches) — with the abstract as a preview,
so you don't have to eyeball each title against a separate search:

```python
get {"path": "semanticscholar/get", "id": "wang tile guided self assembly"}
```

**Skip what a draft already cites.** `exclude=` accepts a mixed list of
paper slugs/ids AND containers — a whole draft (`dr…`) or a draft-chunk
subtree (`dc…`) — resolved server-side to every paper cited anywhere
within (`[pa…]` direct, `[pc…]` via its owning paper, `[fi…]` via a
claim hub's grounding/supporter papers). The canonical "find sources
this draft doesn't already have" query:

```python
get {"path": "semanticscholar/get", "id": "wang tile guided self assembly", "exclude": ["dr42995"]}
search {"t": "paper", "q": "wang tile guided self assembly", "exclude": ["dr42995"]}
```

The first widens the net to the open literature (flagged); the second
finds the best already-held chunk per paper the draft doesn't cite yet.
`exclude=["dc<subtree-chunk>"]` narrows either to one section's cite
closure instead of the whole draft.

**Accept a `NEW` hit** — mint it into the acquisition backlog the same
one-step way as any other stub, using the DOI/arXiv id the hit carries:

```python
create {"path": "paper/put", "doi": "<doi from the NEW hit>"}
```

## Why did a stub disappear from the backlog without a PDF?

`fetch_oa` checks each claimed stub's own DOI against Crossref *before*
trying to download it. A **retraction** has nothing worth chasing an OA
copy for: the worker stamps `retraction_status='retracted'`, drops a
`retraction_skip` event instead of a fetch attempt, and `view='stubs'` /
`view='chase-queue'` stop listing it. A **correction** or **expression
of concern** is only a flag: the worker stamps the status (so the reader
banner shows it) but still fetches the PDF — so those stubs stay in the
backlog until acquired, and the gate re-checks them each pass to catch a
later escalation to `retracted`. Confirm via `get {"path": "paper/get", "id": "pa<N>"}`, which shows the status on the ref.

## See also

- [[precis-paper-help]] — read, cite, search held papers (+ S2 nav)
- [[precis-identify-publication-help]] — abstract/byline/citation to a verified manuscript
- [[precis-finding-help]] — chasing un-ingested DOIs
- [[precis-search-help]] — search args incl. view=
