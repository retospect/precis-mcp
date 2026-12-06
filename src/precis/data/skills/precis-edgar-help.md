---
id: precis-edgar-help
family: tools
title: precis — find, read, compare SEC filings
summary: SEC EDGAR filings — accession ids, fetch-as-ingest, biblio/body/toc/diff views, quarter-to-quarter comparison
answers:
  - how do I fetch an SEC filing by accession number?
  - how do I compare a company's filings quarter to quarter?
  - how do I find a filing by topic instead of accession number?
  - how do I list all of a company's filings?
applies-to: get/search/tag/link (kind='edgar')
status: active
tags: [external-sources]
kinds: [edgar]
---

# precis-edgar-help — find, read, compare SEC filings

SEC EDGAR filings (10-K, 10-Q, 8-K, S-1, …) are public-record documents
fetched from the free SEC APIs. Read-only from the agent side. A filing's
canonical address is its **accession number** (`0000320193-23-000106`) —
the fetch key and durable identity. The record handle `ed<id>` and chunk
handles also resolve on input once a filing is held.

The SEC APIs need **no credentials**, only a descriptive `User-Agent`.
The kind is **available on every host** — the User-Agent defaults to a
descriptive repo string (set `PRECIS_EDGAR_USER_AGENT` to add a contact
email) and the on-disk cache root defaults under `~/.cache/precis/`
(override with `PRECIS_EDGAR_RAW_ROOT`).

## Quickstart — get an NVIDIA filing

```python
get {"path": "edgar/get", "id": "ticker:nvda"}  # list NVIDIA's recent filings
get {"path": "edgar/get", "id": "cik:1045810"}  # same, by CIK (NVIDIA Corp)
get {"path": "edgar/get", "id": "<accession-from-the-list>"}  # open one (e.g. the latest 10-K)
```

Resolve the company → pick a filing from the list → `get` its accession to
fetch, parse into section-labelled blocks, and read. Then `view='diff'`
compares it to NVIDIA's prior same-form filing.

## Read a filing by accession number

```python
get {"path": "edgar/get", "id": "0000320193-23-000106"}  # fetch (first time)
get {"path": "edgar/get", "id": "0000320193-23-000106", "view": "biblio"}  # bibliographic table
get {"path": "edgar/get", "id": "0000320193-23-000106", "view": "body"}  # full filing text
get {"path": "edgar/get", "id": "0000320193-23-000106", "view": "toc"}  # clustered table of contents
get {"path": "edgar/get", "id": "0000320193-23-000106", "view": "diff"}  # quarter-to-quarter changes
```

First `get` for an unknown accession fetches the submissions index + the
primary document from SEC, parses it into **section-labelled** blocks
(each block tagged with its 10-K Item / 8-K item code), persists, and
renders. From then on it's local — `search` lists it and `~chunk`
selectors work.

Accession format is `<10-digit-cik>-<2-digit-year>-<6-digit-seq>`; the
dashless form `000032019323000106` is also accepted (dashes re-inserted).

```python
get {"path": "edgar/get", "id": "0000320193-23-000106~5"}  # single block
get {"path": "edgar/get", "id": "0000320193-23-000106~5..12"}  # block range
```

## List a company's filings

```python
get {"path": "edgar/get", "id": "ticker:nvda"}  # resolve ticker → CIK, list recent filings
get {"path": "edgar/get", "id": "cik:1045810"}  # same by CIK (NVIDIA Corp)
get {"path": "edgar/get", "id": "ticker:aapl"}  # any ticker works
get {"path": "edgar/get", "id": "cik:320193"}  # or a bare CIK
```

Lists the company's recent filings from the submissions index (does not
ingest). Each row is a `get {"path": "edgar/get", "id": "<accession>"}` you can open.

## Compare quarter to quarter (the interesting bits)

```python
get {"path": "edgar/get", "id": "<current-accession>", "view": "diff"}
```

`view='diff'` aligns the filing against the **prior same-form filing**
for that company (10-Q vs previous 10-Q, 10-K vs previous 10-K), section
by section, and reports the material changes: new / removed sections and
paragraph-level additions (new risk factors, changed MD&A language, …).

It also stamps queryable tags on the current filing:

- `changed:item-1a`, `changed:item-7`, … — one per materially changed section;
- `new-risk-factor` — when Item 1A gained paragraphs.

The prior filing must already be ingested. Ingest it first via the
company list above, then re-run the diff. Find all filings that changed
their risk factors:

```python
search {"t": "edgar", "q": "...", "tags": ["changed:item-1a"]}
search {"t": "edgar", "q": "...", "tags": ["new-risk-factor"]}
```

## Find a filing by topic

```python
search {"t": "edgar", "q": "climate risk disclosure"}
search {"t": "edgar", "q": "going concern", "tags": ["form:10-k"]}
search {"t": "edgar", "q": "cyber incident", "tags": ["form:8-k", "cik:320193"]}
search {"t": "edgar", "q": "revenue recognition", "reach": "remote"}
```

Returns local + remote EDGAR full-text hits merged by accession;
locally-stored rows are marked `[local]`, remote rows `[edgar]`.
`form:` / `cik:` / `ticker:` tags lift to the EDGAR full-text query;
open prefixes like `topic:` narrow only the local leg.

If you search an accession-shaped string and it misses, the error points
at `get {"path": "edgar/get", "id": "<id>"}` to fetch it directly.

## Scope search to one filing

```python
search {"t": "edgar", "q": "supply chain", "scope": "0000320193-23-000106"}
```

Same hybrid search, restricted to one filing's blocks — combine with the
section labels to answer "where does this 10-K discuss X?".

## Tag or cross-link a filing

You can't — filings are read-only: `edgar/tag`, `edgar/link` and `edgar/put`
all refuse. Record observations in a memory note with the filing address. The tags that *exist* are auto-applied at ingest — `form:<lower>`,
`cik:<digits>`, `fiscal-year:<yyyy>` — and work as search filters:

```python
search {"t": "edgar", "q": "risk factors", "tags": ["form:10-k"]}
```

Closed-prefix axes for edgar: `SRC:`, `CACHE:`. Company
name / ticker / form live in `refs.meta`, not as tag rows.

## Write a note about a filing

Filings are read-only — `edgar/put` raises `Unsupported`.
Record the source address in a memory note:

```python
create {"path": "memory/put", "text": "<note>\nSource: ed40; reviewed <UTC date>."}
```

## See also

- [[precis-overview]] — verbs and kinds.
- [[precis-patent-help]] — sibling public-record kind.
- [[precis-search-help]] — search mechanics.
- [[precis-tags]] — axis vocabulary.
