---
id: precis-preflight
family: evidence
title: precis — manuscript preflight (retraction + citation audit)
summary: manuscript preflight — retraction checks, citation audit, severity reporting before submission
answers:
  - how do I check my references for retractions before submitting a manuscript?
  - what do the severity emojis in a preflight report mean?
  - how do I verify a DOI's metadata actually matches the paper I think I'm citing?
  - how do I check whether my own sources cite retracted work?
applies-to: provenance/get
kinds: [provenance]
tags: troubleshooting, external-sources
status: active
---

# precis-preflight — audit a manuscript's citations before release

Run before submission to find citations that are retracted, under
Expression of Concern, have a correction, or point at the wrong paper.

## Audit a manuscript's bibliography
## Check my references for retractions before submitting
## Pre-flight my bib file

Collect every cited DOI from the bib and pass them in one call
(comma, whitespace or newline separated):

```python
get {"path": "provenance/get", "q": "10.1234/foo, 10.5678/bar, 10.9999/baz"}
```

🔴 must be fixed; 🟠 needs human judgement; 🟡 is usually housekeeping;
🟢 is fine; ⚪ is an unresolvable DOI.

## Read the report
## What the severity emojis mean
## How do I interpret preflight output?

```text
Provenance check — 250 DOIs · 2026-05-30

3/250 resolved · 🔴 1 · 🟠 3 · 🟡 12 · ⚪ unknown: 2

-- 🔴 Blocker (1) --

#47 · `10.1234/foo` — Smith 2019
  _The retracted paper title_
  - 🔴 retraction · 2022-08-14 · notice DOI: `10.1234/foo-r1`
    - Reasons: +Falsification/Fabrication of Data; +Misconduct

-- 🟠 Review (3) --

#119 · `10.9999/baz` — Lee 2022
  - 🔴 cites retracted `10.x/contested-source`
```

- 🔴 **Blocker** — retracted. Drop the citation or replace the argument.
- 🟠 **Review** — Expression of Concern, cites retracted work, or
  metadata mismatch. Human judgement.
- 🟡 **Correction** — corrigendum / erratum. Skim; mostly housekeeping.
- 🟢 **Info** — clean.
- ⚪ **Unverified DOI** — not in Crossref; may be DataCite or another agency. Check the source.
- ⚪ **Malformed DOI** — doesn't match `10.<digits>/<suffix>`.

`#N` is the 1-based position of the DOI in your input — use it to
locate the citation in your bib.

## Catch the "right DOI, wrong paper" case
## Verify that each DOI's metadata matches what I cite
## How do I confirm the DOIs resolve to the papers I think they do?

Requires structured input (DOI + title + authors + year):

```python
get {"path": "provenance/get", "view": "verify", "q": "\n[{\"doi\": \"10.1234/foo\", \"title\": \"Quantum widgets in surface codes\",\n  \"authors\": [\"Smith\"], \"year\": 2019},\n {\"doi\": \"10.5678/bar\", \"title\": \"...\", \"authors\": [\"Doe\"], \"year\": 2023}]\n"}
```

Flags any DOI whose Crossref title or first author doesn't match
your supplied bibliographic data. Handles diacritics and German
phonetic alternates (`Müller` ↔ `Mueller`).

## Check whether my citations themselves cite retracted work
## Run a transitive cite-walk one level deep
## Audit depth-1 — do my sources cite bad papers?

```python
get {"path": "provenance/get", "q": "10.x/a, 10.x/b, ...", "transitive": true}
```

Clean-itself papers that cite retracted sources get promoted to 🟠.

## Get candidate suggestions for unverified DOIs

```python
get {"path": "provenance/get", "view": "verify", "q": "[{\"doi\": \"10.1234/typo\", \"title\": \"...\"}]", "suggest_candidates": true}
```

The unverified DOI (status `unknown`) stays as given — no auto-substitution. The report lists
possible Crossref matches; verify and replace by hand.

## Decide whether "cites retracted work" matters

The citing paper might cite the retracted source for unrelated
background, alongside alternatives, or while explicitly noting the
retraction — none load-bearing. Or the retracted claim might be
foundational. Read the citing paper's use of the source (usually one
paragraph) and decide.

## Pre-release sequence

1. Extract the DOIs from the bib.
2. Run the batch with `"transitive": true`.
3. Fix 🔴 first — non-negotiable.
4. Read 🟠; decide per-citation.
5. Skim 🟡 for substantive corrections.
6. Resolve ⚪ — confirm unverified DOIs at the source; fix typos.
7. Re-run until clean.

## See also

- [[precis-provenance-help]] — full provenance kind docs
- [[precis-paper-help]] — ingest notice DOIs as papers
- [[precis-doi-resolution]] — DOI canonicalisation rules
- [[precis-citation-help]] — verifier workflow for writing
