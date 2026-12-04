---
id: precis-cite-paper-help
family: evidence
title: precis — how do I cite a paper?
summary: the cite-a-paper router — a cite is always a finding hub `[fi<id>]`, except a typed software/dataset record cited whole as `[pa<id>]`; hub exists → cite it; paper in corpus → ground a hub on its passages and cite that; paper not held → stub, wait, then ground; empirical claim with no primary held → chase finding `[fi<id>]`
answers:
  - what's the right way to cite a paper that's already in the corpus?
  - how do I cite a paper I only have a DOI for, that isn't ingested yet?
  - I read a number in a review — how do I trace it back to who actually measured it?
  - should I use an inline handle, a finding, a citation record, or bibtex?
  - how do I add a cite to a draft chunk while keeping its prose?
applies-to: paper/get, paper/put, finding/put, finding/link, citation/put, todo/put, draft/edit, search
status: active
tags: [drafting, orientation]
kinds: [paper, citation, finding, todo, draft]
---

# precis-cite-paper-help — how do I cite a paper?

This is the **router** for "I'm writing and I need to cite something."
You never cite a paper directly — the one exception is a typed
software/dataset *record* with no passages, cited whole as `[pa<id>]`
(branch 4 below). Otherwise a citation in a draft is a **finding
hub handle written inline**, `[fi<id>]`; the paper's passages
(`[pc<id>]`, or `[pk<id>]` for a patent) are the hub's *grounding*,
attached as evidence edges. Citing is a short decision about *which
hub* to drop in — and, when none exists, about which passages to mint
one on. The full four-step procedure (search hubs → ground + mint →
adversarial search → cite) is [[precis-citation-help]]; this file
routes you to the branch that matches what you have.

## Add a cite, keep the prose
## Add evidence to a cite already in the chunk without editing its prose

**The chunk already cites a finding hub:** attach the supporting passage
to that hub; the chunk's text, including `[fi<id>]`, stays unchanged:

```python
create {"path": "finding/link", "id": "fi42", "rel": "corroborates", "target": "pc293"}
```

This adds evidence to the shared hub, affecting every passage citing it;
it does not force a separate bibliography entry for the new paper.
Hub editing details: [[precis-taproot-hub-edit-help]].

**The chunk has no matching hub cite:** find or mint a grounded hub
(below), then insert its returned handle beside the supported claim:

```python
create {"path": "draft/edit", "id": "dc41", "mode": "insert", "find": "claim ends here.", "text": " [fi42]", "where": "after"}
```

Copy an exact, unique `find=` span from `get {"path": "draft/get", "id": "dc41"}`.
Insertion preserves the words but changes the chunk text by adding a
marker; there is no chunk-level citation door that leaves its text
byte-for-byte unchanged when no matching hub is already cited.

## How do I cite a paper?
## I want to add a citation to my manuscript
## What's the right way to reference a source here?

**The rule (Reto, 2026-10-07):** a citation is a link to a grounded
finding; every other link is an aid and drops on export. That keeps drafts
source-only and makes the fisheye walk useful during authoring. If the walk
surfaces a claim that lives only in a memory or concept node, mint or find
a finding before citing it — that curation pressure is intended.

Three questions, in order:

1. **Does a finding hub already assert this claim?**
   `search {"t": "finding", "q": "<the claim>", "status": "*", "mode": "semantic"}`
   — same claim, same scope → cite `[fi<id>]` (after the adversarial
   check, [[precis-citation-help]] step 3). Done.
2. **Is the paper in the corpus?** `search {"t": "paper", "q": "<topic or phrase>"}` or `get {"path": "paper/get", "id": "<DOI>"}`.
   - **Yes** → ground a hub on its supporting passages, cite the hub
     (below: *Cite a paper that's in the corpus*).
   - **No** → request it, wait, then ground (below: *Cite a paper we
     don't have yet*).
3. **Is the claim empirical and its *primary* source not held?**
   ("2.4 kV gate bias", "12% efficiency" read in a review) → register
   a chase finding (`finding/put`) and cite that in-flight `[fi<id>]`; the
   chase walks the citation chain back ([[precis-finding-help]]).
4. **A software / dataset record, not a paper?** (a Zenodo release DOI,
   a dataset landing page — a `pa<id>` with no passages to quote) →
   cite it **whole** as `[pa<id>]`; no hub is grounded (below: *Cite a
   record — software and datasets*).

You may *optionally* mint a `citation/put` verification record
alongside (claim + `verifier_confidence`) — not how you cite and not
what builds the bibliography ([[precis-citation-help]]).

## Cite a paper that's in the corpus
## Ground a hub on the paper's passages, then cite the hub

Find the passages, read them, mint (or converge onto) the hub, cite it:

```python
search {"t": "paper", "q": "<the claim's most distinctive phrase>"}  # → pc<id> handles
get {"path": "paper/get", "id": "pc234"}  # read it; the chunk must state the claim's core
get {"path": "paper/get", "id": "pa5", "view": "claims"}  # hubs this paper already grounds — cite one if it fits
create {"path": "finding/put", "title": "<one self-contained claim sentence>", "supporters": [{"paper": "pa5", "source_handle": "pc234"}]}
# → "claim hub fi<id>" — cite [fi<id>]
```

```text
Aqueous synthesis yields higher quantum yields than hot-injection [fi41].
```

Several papers back the same claim → several supporters on **one**
hub, never several cites. Several distinct claims → several hubs,
listed together: `[fi41][fi92]`. Sentence rules, scope, notation and
the search-before-mint gate: [[precis-taproot-mint-help]]. Attaching to
a hub that already exists: [[precis-taproot-hub-edit-help]].

Handles are values you **copy from search / get / put output** — never
constructed. The author never types LaTeX citation commands; the export
engine resolves each `[fi<id>]` to its originator paper(s) and renders
one bibliography entry per paper at compile time.

**A memory / thought / other draft is a link, not a citation.** Drop a
`[me<id>]` or `[dc<id>]` handle to record a `related-to` provenance
edge — it never reaches the bibliography.

## Cite a record — software and datasets
## The source has no passage to quote (Zenodo release, dataset)

The one exception to "cite a finding hub": a **record** — a paper ref
typed `record_type` `software` or `dataset` carrying **no passages** — is
cited **whole** as `[pa<id>]`. There is no `pc<id>` to ground a hub on, so
the whole-ref cite is the canonical form: `sync_draft_links` stamps the
`cites` edge `cite_mode='record'`, the whole-paper hint and hygiene list
skip it, and exports emit `@software` / `@dataset` (version, publisher,
DOI) instead of a venue-less `@article`.

```python
create {"path": "paper/put", "doi": "10.5281/zenodo.22863181"}  # auto-typed from DataCite
create {"path": "paper/put", "id": "pa496283", "record_type": "software"}  # or declare it
search {"t": "paper", "q": "…", "record_type": "software"}  # list records
```

`record_type=` is refused on a paper carrying passages — normal papers
stay on the hub rules above — and a claim *about* the record's behaviour
still needs a passage-grounded hub (its README, its paper).

## Get a formatted reference string for a paper
## BibTeX / RIS / EndNote for a paper

You rarely need this — the export engine builds the bibliography from
the inline handles. For a formatted string, address the paper by its
`pa<id>` handle:

```python
get {"path": "paper/get", "id": "pa<id>", "view": "bibtex"}  # \bibitem / BibTeX
get {"path": "paper/get", "id": "pa<id>", "view": "ris"}  # RIS
get {"path": "paper/get", "id": "pa<id>", "view": "endnote"}  # EndNote
```

## Cite a paper we don't have yet
## I only have a DOI / arXiv id — the paper isn't ingested
## How do I cite a paper that isn't in the corpus?

Three steps: **request it → park a todo that waits for it → ground and
cite once it lands.**

**1. Request the paper (mint a stub).** The open-access fetcher chases
a PDF for any stub carrying a resolvable id:

```python
create {"path": "paper/put", "doi": "10.1038/nature10352"}  # best — resolvable id
create {"path": "paper/put", "title": "…", "arxiv": "2401.00001"}  # or an arXiv id
create {"path": "paper/put", "identifier": "s2:<id>"}  # or a Semantic Scholar id
create {"path": "paper/put", "title": "Some paper with no DOI yet"}  # title-only backlog stub
```

A **stub only** — never a body (bodies are import-only); idempotent.
Full contract: [[precis-stubs-help]].

**2. Park a todo that waits for the paper to appear.** A
`meta.auto_check` of type `paper_ingested` resolves true once the paper
exists *and* has at least one embedded chunk (citable, not just
requested):

```python
wait = create {"path": "todo/put", "parent_id": "<your writing todo>", "text": "[auto] wait for 10.1038/nature10352 ingested+indexed", "meta": {"auto_check": {"type": "paper_ingested", "doi": "10.1038/nature10352", "timeout_at": "2026-07-10T00:00:00+00:00"}}}  # surface a stalled fetch
# block the writing leaf behind it so it leaves the doable rotation:
create {"path": "todo/link", "id": "<your writing leaf>", "target": "todo:<wait.id>", "rel": "blocked-by"}
```

The waiting leaf flips to `STATUS:done` when the paper lands (or
`STATUS:auto-timeout` if the fetch stalls past `timeout_at`) —
[[precis-auto-todo-help]].

**3. Ground and cite once it's in.** The paper is now a normal corpus
paper — go back to *Cite a paper that's in the corpus*.

If you can't wait (the source may never be open access), register a
chase finding (`finding/put`) against the chunk where you read the claim and
cite that `[fi<id>]` meanwhile — next section.

## Cite an empirical claim and chase it to the primary source
## I read a number in a review — find who actually measured it
## Track a claim back to where it was first reported

**Ground on the paper that did the work, never the paper that mentions
it.** A review's summary, a prior-art/related-work section, an
introduction citing someone else's result — all hearsay, not a source.
Standards here are stricter than for human-authored prose: a
machine-made citation error is judged the way a self-driving-car
fatality is judged against a human driver's, far more harshly — so
provenance has to be airtight, chunk → paper → hub → claim, no hop
skipped. Search with text phrased like the *answer*, not the question,
and skim past any hit sitting in an introduction/background/related-
work block (check the paper's `view='toc'`). **A hanging, uncited
claim beats a hearsay one** — leave it unresolved rather than ground a
hub on the secondhand mention.

Register a chase finding, cite it inline as `[fi<id>]`, and let the
worker walk the chain:

```python
create {"path": "finding/put", "title": "gate-bias 2.4 kV / 30 s on Si/SiO2", "body": "2.4 kV across the 50 nm gate oxide for 30 s, Cu top contact, N2.", "cited_in": "miller23a~42"}  # the chunk where YOU read it (corpus handle)
# → cite [fi<id>] inline; the chase grounds it on the primary once found
```

**`cited_in=` wants a corpus handle, not a DOI.** `cited_in='doi:…'` is
**rejected**. Point it at the paper chunk you read the claim in (its
`pc<id>` handle). If that source isn't held either, stub + wait for it
first (above), then register the finding against its chunk. Full chase
contract: [[precis-finding-help]].

## inline handle vs finding vs citation vs bibtex — which do I use?

| You have… | Use | Gives you |
|---|---|---|
| A hub that asserts your claim at your scope | inline `[fi<id>]` | the living cite; resolves to the current originator(s) |
| A corpus chunk that backs the claim | ground: `[pc<id>]` (or `[pk<id>]` for a patent) as `source_handle` on a hub, cite `[fi<id>]` | a passage-grounded evidence edge under one shared hub |
| A claim whose *primary* source must be chased | chase `finding/put`, cite `[fi<id>]` | an in-flight cite + worker chase |
| A paper that disagrees with the hub | `finding/link` with `rel="disputes"` + cite both hubs where the prose says so | a visible, non-blocking disagreement |
| Our own note/thought/draft as provenance | inline `[me<id>]` / `[dc<id>]` | a `related-to` link, **not** a bibliography entry |
| Optional verification audit of a claim | `citation/put` (claim + `verifier_confidence`) | a verification record (not required to cite) |
| A formatted reference string for a paper | `get {"path": "paper/get", "id": "pa<id>", "view": "bibtex"}` (or `"ris"`) | a BibTeX/RIS string |
| A paper to cite that we don't hold | `create {"path": "paper/put", "doi": "<doi>"}` + waiting todo | a stub the fetcher chases |

A literature-review sentence typically does all of this over its life:
stub the missing source, wait, ground a hub on its passage, check for
disputes, cite `[fi<id>]`.

## See also

- [[precis-citation-help]] — the four-step cite procedure (search hubs → ground + mint → adversarial → cite).
- [[precis-read-for-question]] — you have a *question*, not a sentence to cite: the reading loop that leaves hubs behind.
- [[precis-taproot-mint-help]] — admissibility, scope, notation, search-before-mint.
- [[precis-taproot-hub-edit-help]] — attach, reword, merge an existing hub.
- [[precis-check-source-help]] — find the chunk, read its surrounds, judge support.
- [[precis-finding-help]] — chase a claim to its primary source.
- [[precis-stubs-help]] — request a paper we don't hold.
- [[precis-auto-todo-help]] — a todo that waits for the paper to appear.
- [[precis-paper-help]] — find/read papers; `pa<id>`/`pc<id>` handles; bibtex/ris views.
- [[precis-write-paper-help]] — claim-level citation density discipline.
- [[precis-bibliography-help]] — read side: who cites this paper.
