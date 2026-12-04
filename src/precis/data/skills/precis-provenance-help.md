---
id: precis-provenance-help
family: evidence
title: precis — retraction and amendment checks for DOIs
summary: publication health checks — retractions, expressions of concern, corrections by DOI
answers:
  - how do I check whether a single DOI has been retracted before citing it?
  - how do I check a whole manuscript's bibliography for retractions at once?
  - how do I verify a DOI actually matches the bib entry I have for it?
  - how do I chase retractions one citation-hop deep?
applies-to: provenance/get
kinds: [provenance]
tags: troubleshooting, external-sources
status: active
---

# precis-provenance-help — has this paper been retracted?

`provenance` checks publication health for one or many DOIs:
retractions, expressions of concern, corrections, and what each
cited paper says. Run it before citing or shipping anything that
references a DOI.

## Check whether a DOI has been retracted
## Is this paper safe to cite?
## Preflight a single DOI before quoting it

```python
get {"path": "provenance/get", "id": "10.1038/nature05095"}
```

URL forms and `doi:` prefixes are canonicalised before lookup.
`id=` and `q=` are interchangeable for the single-DOI case.

## Check a batch of DOIs at once
## Preflight a manuscript's reference list
## Run provenance over many DOIs in one call

```python
get {"path": "provenance/get", "q": "10.1038/nature05095, 10.5678/foo, 10.9999/bar"}
```

Comma, whitespace, or newline-separated. Every result carries a
1-based `input_index` (`#3`, `#47`) that's stable across views, so
follow-up actions can reference the same entry regardless of
which severity bucket it landed in.

## Read the severity report

```text
🔴 Blocker    — retracted / withdrawn / removed; don't cite without addressing
🟠 Review     — Expression of Concern, cites a retracted work, or metadata mismatch
🟡 Correction — corrigendum / erratum / addendum; usually housekeeping
🟢 Info       — clean, or informational notice (clarification, new version)
```

Malformed DOIs surface in their own section, likely mistyped. Unverified
DOIs (no Crossref record) may be registered with another agency such as
DataCite, so check the source before calling them wrong. The tool never
silently substitutes.

## Pick a view for the output

```python
get {"path": "provenance/get", "q": "..."}  # full triaged markdown
get {"path": "provenance/get", "q": "...", "view": "blockers"}  # only 🔴 + 🟠
get {"path": "provenance/get", "q": "...", "view": "json"}  # structured payload
get {"path": "provenance/get", "q": "...", "view": "exists"}  # compact ✓/✗ per DOI
get {"path": "provenance/get", "view": "verify", "q": "<bib>"}  # adds metadata-mismatch section
```

`view='blockers'` shows a count of hidden 🟡/🟢 entries at the
bottom. `view='json'` carries every field including raw scores and
`input_index`.

## Verify that a DOI matches its bib entry
## Catch DOIs pointing to the wrong paper
## My LLM-generated bibliography has DOIs — are they right?

```python
get {"path": "provenance/get", "view": "verify", "q": "\n  [{\"doi\": \"10.1038/nature05095\", \"title\": \"...\",\n    \"authors\": [\"Hwang\"], \"year\": 2005},\n   {\"doi\": \"10.1234/foo\",         \"title\": \"Quantum widgets\",\n    \"authors\": [\"Smith\"],  \"year\": 2019}]\n"}
```

A real DOI pointing to a *different* paper than the bib claims is
a worse failure than an unverified DOI. `view='verify'` adds a **⚠️ Metadata
mismatch** section between Blockers and Review with per-field
diff: title (fuzzy match), first-author surname, year ±1.

## Surface candidate DOIs when one is unverified

```python
get {"path": "provenance/get", "view": "verify", "q": "[{\"doi\": \"10.x/typo\", \"title\": \"...\", \"authors\": [...], \"year\": 2019}]", "suggest_candidates": true}
```

On an unverified DOI with bib hints, shows Crossref candidate matches as
advisory only — the supplied DOI's status stays `unknown`.

## Chase retractions one level deep

```python
get {"path": "provenance/get", "q": "...", "transitive": true}
```

For each parent, also checks its references. A clean paper that
cites a retracted source is promoted into the 🟠 Review bucket.

## What gets written to the store

When the parent paper is locally ingested, calling `provenance`
writes through:

- Retraction and EoC notices ingest as their own `paper` refs,
  tagged `STATUS:notice`. Corrigenda don't auto-ingest.
- A `retracted-by` / `corrected-by` / `concern-raised-by` link
  attaches the parent to each notice.
- `STATUS:retracted` / `STATUS:concern` / `STATUS:corrected` tag
  applied to the parent.

After this, `get {"path": "paper/get", "id": "pa<id>"}` reads the notice text
by its handle; the notice line in the report names it as `notice: pa<id>`.

If the parent isn't in the store, the report is informational —
nothing is written. Ingest first to capture the retraction graph.

## Read the reason a paper was retracted

When the local Retraction Watch cache is populated, notice lines
gain a reason sub-bullet:

```text
- 🔴 Retraction (RW) · notice DOI: 10.1126/science.1124926
  - Reasons: Falsification/Fabrication of Data; Investigation by
    Company/Institution; Misconduct - Official Investigation(s)
    and/or Finding(s); Misconduct by Author
```

`(RW)` means the notice came from the Retraction Watch cache. If
the cache is empty, ask the user to run
`precis jobs sync-retraction-watch --mailto <addr>` (monthly cron
is the intended cadence). Crossref-only notices still appear,
without the reasons sub-bullet.

## When the two sources disagree

Crossref carries the *fact* of a retraction; RW carries the *why*
plus pre-CrossMark notices Crossref never received (the Hwang
stem-cell paper is the canonical case — retracted 2006, Crossref
still reports it clean). When both have data for the same notice
DOI, Crossref's `update_type`/date drives the line and RW's
reasons drive the sub-bullet. Dedup is by `notice_doi`; an RW record
without a DOI is kept apart, shown with its `Retraction Watch Record ID`.

If Crossref times out but RW cache has data, the report still
goes through with a `⚠️ Crossref unavailable` banner.

## Preflight a whole manuscript from the CLI

```bash
precis jobs check-provenance --refs preflight.txt --out preflight.md
precis jobs check-provenance --refs preflight.txt --view blockers
precis jobs check-provenance --refs preflight.txt --view json --out preflight.json
```

DOI-per-line input file. See `precis-preflight` for the full
manuscript-release recipe.

## See also

- [[precis-preflight]] — manuscript-release recipe
- [[precis-paper-help]] — ingest a paper so writes-through take effect
- [[precis-doi-resolution]] — DOI canonicalisation rules
- [[precis-overview]] — verbs and kinds
