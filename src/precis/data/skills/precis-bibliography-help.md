---
id: precis-bibliography-help
family: evidence
title: precis — read citations that cite a paper
summary: read side of citations — list verified claims pointing at a paper with quotes and confidence
answers:
  - how do I see which claims have been verified against a paper?
  - what does each column in a bibliography listing mean?
  - what's the difference between the bibliography (the citation kind) and an inline [fi<id>] cite?
  - how do I find citations across all papers, not just one?
applies-to: paper/get (view='bibliography')
status: active
tags: [verbs]
kinds: [paper, citation, draft]
---

# precis-bibliography-help — read citations that cite a paper

The bibliography view lists everything that cites a given paper: the
verified `citation` records pointing at it **and** the drafts that
cite it inline. Read-side counterpart to authoring citations
(`precis-draft-help`).

When a draft cites a finding hub inline (`[fi<id>]`), or a legacy bare
paper-chunk handle `[pc<id>]`, the cite resolves to the paper(s) behind
it and materialises a `cites` graph edge from the draft to the paper.
So drafts surface
here in "who cites this paper" alongside `citation` records —
citations are to the literature, and a draft pointing at a paper chunk
is exactly that. (A draft pointing at a memory or another draft via
`[me<id>]`/`[dc<id>]` is a `related-to` **link**, not a citation, and
never appears in a bibliography.)

A **whole-record cite** works the same way on the read side: a draft
citing a typed software/dataset record whole (`[pa<id>]`, edge stamped
`cite_mode='record'` — see `precis-draft-cite-help`) surfaces here in
its cited-by list, and exports emit `@software`/`@dataset` (EndNote
Computer Program / Dataset) entries carrying `version`, `publisher`,
DOI and URL — never a `journaltitle`.

## See which claims have been verified against a paper
## Read the citations that cite a paper
## Who has cited this paper, and for what claim?

Address the paper by its `pa<id>` handle:

```python
get {"path": "paper/get", "id": "pa312", "view": "bibliography"}  # pa<id> handle
```

```text
# collins06 bibliography — 3 citations

{id	claim	source	conf	quote}
ci42	MOF X achieves 12% FE for CO2 reduction	pc7	0.95	"we observed 12% Faradaic efficiency for CO2 reduction at -0.3 V"
ci51	Cu-MOF synthesis yields above 85% in solvothermal	pc3	0.91	"Yields exceeded 85 percent in all batches"
ci67	Operating window: −0.3 to −0.5 V vs RHE	pc14	0.88	"the device sustained −0.3 V vs RHE for 200 h"
```

One row per citation, oldest first. Empty for a paper nothing has
cited yet — that's the normal state for a freshly-ingested paper.

## What each column means

- `id` — `ci<N>` handle. Paste into `get {"path": "citation/get", "id": "ci<N>"}` (or
  `get {"path": "citation/get", "id": 42}`) for the full record (verifier caveats,
  verified-at timestamp).
- `claim` — the persisted assertion, truncated to ~80 chars.
- `source` — the chunk handle the quote came from (`pc<chunk_id>`; a range
  still renders as `<slug>~A..B`).
- `conf` — verifier confidence in `[0.0, 1.0]`; `?` if unset.
- `quote` — verbatim text from the source chunk, truncated to ~120 chars.
  Treat as verbatim — never paraphrase.

## Drill into one citation

```python
get {"path": "citation/get", "id": "ci42"}  # full record, by handle
get {"path": "citation/get", "id": 42}  # equivalent
```

## Find citations across all papers

```python
search {"t": "citation", "q": "CO2 reduction Faradaic efficiency"}
get {"path": "citation/get", "id": "/recent"}
```

The bibliography view is scoped to one paper. To browse citations
across the corpus, query the `citation` kind directly.

## Bibliography vs short-form citation

The bibliography lists *what cites this paper*. To cite the paper
in a draft you write a finding-hub handle `[fi<id>]` inline, the hub
grounded on the paper's chunk (see `precis-citation-help`) — you never
hand-author a BibTeX key;
the export engine renders `\cite{}` + one bibliography entry per paper
at compile time. To fetch a short-form entry for external use:

```python
get {"path": "paper/get", "id": "pa312", "view": "bibtex"}
get {"path": "paper/get", "id": "pa312", "view": "ris"}
```

## Re-verification appears as a new row

Citations are write-once. A second verification of the same claim
against a different quote creates a fresh `citation` row; both
appear in the bibliography so the audit trail survives.

## See also

- [[precis-draft-help]] — write-side: inline [fi<id>] citations in a draft
- [[precis-citation-help]] — the citation kind + verifier loop
- [[precis-paper-help]] — paper views, pa<id> handle, short-form cite
- [[precis-link-help]] — the cites relation in the graph
