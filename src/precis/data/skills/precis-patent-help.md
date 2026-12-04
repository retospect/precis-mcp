---
id: precis-patent-help
family: patent
title: precis — find, read, cite patents
summary: patent reading — DOCDB ids, EPO OPS fetch, biblio/claims/description/abstract views
answers:
  - how do I open a patent by handle or DOCDB id?
  - how do I find a patent by topic when I don't know its id?
  - how do I list patents already in my local store?
  - how do I get a BibTeX entry for a patent?
  - how do I filter patents by tag or cite one from a paper or memory?
applies-to: patent/get, search t="patent"
status: active
tags: [addressing, workflow]
kinds: [patent]
---

# precis-patent-help — find, read, cite patents

Patents are public-record documents fetched from EPO OPS. Read-only
from the agent side. Once a patent is held, its canonical address is
the **record handle** `pt<id>` (e.g. `pt40`); blocks are chunk handles
`pk<id>`. The DOCDB publication number (`ep1234567b1`) is the *fetch
key* — like a DOI, it's how you pull the patent the first time and a
durable external identity. Both resolve in `patent/get`. Use `pt<id>` when
citing a held patent from another record.

## Look up a patent when I have a handle or a DOCDB id
## Open a patent by handle (or DOCDB id)
## I have a publication number — how do I read the patent?

```python
get {"path": "patent/get", "id": "ep1234567b1"}  # fetch by DOCDB id (first time)
get {"path": "patent/get", "id": "pt40"}  # held patent, by handle
get {"path": "patent/get", "id": "pt40", "view": "abstract"}
get {"path": "patent/get", "id": "pt40", "view": "claims"}
get {"path": "patent/get", "id": "pt40", "view": "biblio"}  # bibliographic table
get {"path": "patent/get", "id": "pt40", "view": "description"}
get {"path": "patent/get", "id": "pt40", "view": "toc"}  # structural map: description range + one row per claim
get {"path": "patent/get", "id": "pt40", "view": "bibtex"}
```

First `patent/get` for an unknown DOCDB id fetches from OPS, persists, embeds,
and renders. From then on it's local — `search` lists it (with its
`pt<id>` handle), and `~chunk` selectors work.

`view='claims'` returns only the claim blocks, each prefixed with its
number and whether it is **independent** or which earlier claim(s) it
**depends on** (`view='description'` returns only the description). This
is the freedom-to-operate reading — the independent claims define the
scope a new application must design around. (Patents ingested before this
split render their full body under either view until re-fetched.)

Patent ids only accept the `~` chunk separator. Pass `view=` as a
kwarg; there is no `slug/view` path form.

```python
get {"path": "patent/get", "id": "pk<chunk_id>"}  # single block by handle
get {"path": "patent/get", "id": "ep1234567b1~5..12"}  # block range (ranges stay id~N..M)
```

## What does a DOCDB fetch key look like?
## DOCDB id format

The DOCDB number is a *fetch key* (like a DOI), not an address you
construct — you get the `pt<id>` handle back from `patent/get`/`search`
output. But to pull a patent the first time you supply its DOCDB
number, shape `<cc><digits><letter>[<digit>]`, lowercased:

```python
get {"path": "patent/get", "id": "ep1234567b1"}  # EP grant
get {"path": "patent/get", "id": "us20240123456a1"}  # US application
get {"path": "patent/get", "id": "wo2023123456a1"}  # PCT
```

Country code (`ep`, `us`, `wo`, `cn`, `jp`, ...) is validated
against WIPO ST.3. Inputs are case-insensitive; internal whitespace
is stripped (`EP 1234567 B1` works).

Dotted form (`ep.1234567.b1`) is rejected with a recovery hint
naming the dot-stripped id — the error tells you exactly what to
retry, so trust it and re-issue.

## Find a patent by topic
## Discover patents about a subject
## I don't know any ids — find patents by keyword

```python
search {"t": "patent", "q": "photocatalytic NOx reduction"}
search {"t": "patent", "q": "Z-scheme photocatalysis", "page_size": 20}
search {"t": "patent", "q": "amine carbon capture", "reach": "remote"}
```

Returns local + remote hits merged by DOCDB id; locally-stored
rows are tagged `[local]`. CQL queries, the `reach=` matrix,
saved watches, and the OPS-CQL tag lift live in
`precis-patent-search-help`.

If you search a DOCDB-shaped string and it misses, the error
points at `get {"path": "patent/get", "id": "<id>"}` to fetch it, or
`create {"path": "finding/put"}` to register it as a chase target.

## Refine a search that returns too many patents
## What if there are more hits than I see?

```python
search {"t": "patent", "q": "photocatalysis water splitting", "page_size": 20}
```

Search returns a bounded top-N set, not continuation pages. Refine the
query or narrow `scope=` (`precis-search-help`).

## Find a passage in a patent I have
## Locate where a topic comes up in a specific patent
## Where does this patent discuss X?

```python
search {"t": "patent", "q": "heterojunction", "scope": "pt40"}  # scope by handle
search {"t": "patent", "q": "heterojunction", "scope": "ep1234567b1"}  # DOCDB id also resolves
```

Same hybrid search, scoped to one patent's blocks.

## List patents I've already ingested
## What patents are in my local store?
## Browse locally-stored patents

```python
get {"path": "patent/get"}  # default page (by ingest time)
get {"path": "patent/get", "id": "/recent"}  # newest by ingest time (when YOU added it)
get {"path": "patent/get", "id": "/published"}  # newest by publication date (when EPO published it)
```

`/recent` and `/published` differ: a patent filed in 2002 but
ingested last week is recent-new but published-old.

## Cite a patent
## Get a BibTeX entry for a patent

```python
get {"path": "patent/get", "id": "pt40", "view": "bibtex"}  # or the DOCDB id
```

## Link a paper or memory to a patent

Patent supports `patent/get` and `search`. To create a link, use the paper
or memory as the source and the patent handle as the target.

```python
create {"path": "paper/link", "id": "pa57", "target": "pt40", "rel": "cites"}
create {"path": "memory/link", "id": "me88", "target": "pt40", "rel": "related-to"}
```

## Filter patents by tag

Closed-prefix axes for patent: `SRC:`, `CACHE:`, `cpc:`, `ipc:`,
`applicant:`, `country:`, `kind:`, `family:`. CPC/IPC/applicant
auto-apply at ingest from the OPS bibliographic data. Two open
status tags ride on patents whose full text wasn't available at
ingest: `awaiting-fulltext` and `fulltext-unavailable`. Pass existing
tags to `search {"t": "patent", "tags": []}` to filter results.

## Read a patent family stub

**A patent with no body isn't a fetch failure — it's a family stub.**
When a simple-family sibling of an already-held patent is ingested
(same invention, no new matter), it's stored biblio-only: a real
`pt<id>` with title/CPC/applicant metadata but zero description/claim
chunks, so `view='description'`/`'claims'` and body search come up
empty. It carries a `same-family-as` link to the family's
representative — follow that link (`get {"path": "patent/get", "id": "pt<id>"}`'s link list, or
`search {"t": "patent", "tags": ["family:<id>"]}` for every member) to the
member with the actual text, and read that one instead.

Description paragraphs carry a `PATENT_EXAMPLE:` chunk tag
(`worked`/`prophetic`/`none`) marking whether an example is narrated
as actually performed or merely proposed (legal-claim text always
tags `none`); filter chunk search on it with
`search {"t": "patent", "tags": ["PATENT_EXAMPLE:worked"]}`.

## Write a note about a patent
## I want to put a thought on a patent

Patents are read-only — `patent/put` raises
`Unsupported`. Park notes on a `memory` and link it to the patent:

```python
create {"path": "memory/put", "text": "<note>", "link": "pt40", "rel": "cites"}
```

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-patent-search-help]] — reach=, CQL, watches
- [[precis-patent-power]] — raw OPS CQL grammar
- [[precis-search-help]] — search mechanics
- [[precis-paper-help]] — sibling kind, same ~N..M syntax
- [[precis-tags]] — axis vocabulary
- [[precis-finding-help]] — register a chase target
- [[precis-memory-help]] — notes attached to a patent
