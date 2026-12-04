---
id: precis-paper-ref-help
family: paper
title: precis — repair and maintain paper refs
summary: the doors that fix a paper record — title/venue/year/DOI metadata edits, bylines, identifiers, merging a duplicate pair, re-pointing a merged stub, body ops (drop_body / split_body / move_body_to / reextract), retiring an unwanted paper, re-arming a worker stamp (clear_stamp), attaching a legal PDF; finding and reading papers is precis-paper-help
answers:
  - how do I edit a paper's title, venue, year, DOI or other metadata?
  - a chapter record prints "In: <series>" — how do I add its book title, editors and publisher?
  - how do I fix a wrong or missing author on a paper?
  - how do I re-extract, re-ingest or refetch a paper's PDF body?
  - how do I split or move a ref's body onto another paper (split_body / move_body_to / drop_body)?
  - a worker stamped a paper done/failed — how do I re-run it (clear_stamp)?
  - two live refs are the same paper — how do I merge them?
  - an identifier collision blocked my edit — what now?
  - a merged stub resolves to the wrong paper — how do I re-point it?
  - how do I retire a phantom citation stub?
  - how do I retire an unwanted paper while keeping its body and PDF?
  - a ref holds the wrong paper's body — how do I detach or re-home it?
  - a ref carries one wrong identifier next to right ones — how do I remove just it?
  - the body is another paper's but the attached PDF is right — how do I re-extract it?
  - a stored PDF sits on the wrong ref — how do I move it?
  - the pdf pointer names the wrong file — how do I re-seat it without re-extracting?
  - a converted datasheet kept the donor paper's authors/year — how do I clear them?
  - how do I undo a drop_body or rebuild a ref from its dump?
  - a worker stamped a paper done/failed — how do I re-run it?
  - how do I attach a legal PDF to a body-less stub?
  - the published version is held — how do I retire the preprint ref?
  - every fetch leg failed on a paywalled paper — how does its PDF get in?
applies-to: get/edit/put (kind='paper')
status: active
tags: [workflow]
kinds: [paper]
---

# precis-paper-ref-help — repair and maintain paper refs

A *ref* is the record a `pa<id>` handle names. Finding and reading
papers: [[precis-paper-help]]; the still-to-acquire backlog:
[[precis-stubs-help]]. Every door below is `create {"path": "paper/edit", "id": "<id>"}`
unless noted — `dry_run` previews each, and the repair doors require an
`args_reason` that lands in a ref_event. Three doors also run on
`datasheet/edit` — `clear`, `move_identifier_to`, `pdf_pointer` — a
converted paper's leftover byline/year, identifier rows and pdf pointer
share the same `refs` machinery.

## Quick reference — the edit doors

| I want to … | call |
|---|---|
| fix a wrong/missing author | `"authors": ["Family, Given [iD]"]` |
| repair stub metadata | `"title"`, `"doi"`, `"arxiv"`, `"year"`, `"journal"`, `"entry_type"`, `"abstract"`, `"volume"`, `"issue"`, `"pages"` or `"url"` |
| put a chapter in its book | `"booktitle"`, `"editors"`, `"publisher"` — `"journal"` stays the series name |
| remove one wrong identifier row | `"drop_identifier": {"scheme": "pubmed", "value": "<value>"}, "args_reason": "<why>"` |
| re-home one identifier row | `"move_identifier_to": {"scheme": "<scheme>", "value": "<value>", "to": "<ref>"}, "args_reason": "<why>"` |
| clear a wrong byline or year | `"clear": ["authors", "year"], "args_reason": "<why>"` — what `"authors": []`/`"year"` can't spell |
| fold a duplicate pair | `"merge_into": "<survivor>", "args_reason": "<why>"` |
| re-point a merged stub | `"redirect_to": "<pa>", "args_reason": "<why>"` |
| retire a phantom stub | `"retire": true, "args_reason": "<why>"` (`"retire": false` restores) |
| retire an unwanted paper with body/PDF | `"retire": true, "force": true, "args_reason": "<why>"` (same undo) |
| re-home a wrong body | `"drop_body": true`, `"move_body_to": "<pa>"`, `"split_body": {...}` or `"clear_abstract": true`, each with `"args_reason": "<why>"` (drop_body takes `"keep_pdf": true` to keep the stored pdf) |
| re-extract from the stored pdf | `"reextract": true, "args_reason": "<why>"` — keeps the pdf, queues a `paper_reextract` job; `"pdf_sha256": "<sha>"` names the file when several are attached |
| re-home a stored pdf / adopt an orphan | `"move_pdf_to": "<pa>"` or `"attach_pdf": "<sha>"`, with `"args_reason": "<why>"` — identity-gated on the target's title/DOI |
| re-seat the pdf pointer on a held sha | `"pdf_pointer": "<sha>", "args_reason": "<why>"` — no body change, no re-extract |
| export a ref's full state (undo) | `get {"path": "paper/get", "id": "<pa>", "view": "ops"}` |
| rebuild a ref from its dump | `create {"path": "paper/put", "id": "<pa>", "restore": {"window": 1}, "reason": "<why>"}` |
| download a held PDF | `get {"path": "paper/get", "id": "<pa>", "view": "pdf_link"}` — signed URL, no bytes over MCP |
| upload a local PDF (needs a client that can POST a file) | `create {"path": "paper/put", "id": "<pa>", "pdf_upload_link": true}` → POST the file to the URL → `create {"path": "paper/put", "id": "<pa>", "pdf_upload": "<sha>", "reason": "<why>"}` — single-use link |
| convert a misfiled datasheet | `"convert_to": "datasheet", "args_reason": "<why>"`, optionally `"subtype": "<subtype>"` |
| re-arm a worker pass | `"clear_stamp": "<key>"` (allow-listed keys only) |
| attach a legal PDF (no HTTP client needed — the worker fetches) | `create {"path": "paper/put", "id": "<pa>", "pdf_url": "<url>"}` |
| declare a record as SI | `"supplement_of": "<parent>"` — the SI section in [[precis-paper-help]] |

## See a paper's full byline with identity links
## Get ORCID / OpenAlex / Google Scholar links for a paper's authors
## Fix a wrong or missing author, and record the fix as verified

```python
get {"path": "paper/get", "id": "pa40", "view": "authors"}  # position, source, links, verified tick
create {"path": "paper/edit", "id": "pa40", "authors": ["Goldsmith, Bryan R. [0000-0002-1825-0097]", "Zywucka, N."]}
```

`view='authors'` renders one row per byline position: the display name,
the tier that wrote it, a `✓ verified <date>` mark once ORCID has
cross-checked the row, and up to three links — ORCID (`orcid.org/<iD>`
plus the `oi<id>` node handle when an `orcid` identity node is
linked), OpenAlex, and a Google Scholar name search (links-only —
Scholar has no API). A paper-level Scholar lookup (DOI-keyed when a DOI
is on file, else title) follows the table.

**Tier ladder** (a write only ever raises the paper toward a more
authoritative source): `orcid` (the ORCID cross-check — verifies the row
and stamps its source, but never rewrites the printed byline; the
profile name stays on the `orcid` node) > `crossref`/`openalex`/`s2`
(publisher/index metadata) > `pdf`/`legacy`
(scraped from the PDF) — but `human` (a manual `edit`) always wins over
every later re-resolution. An author with a one-word name on a cited
paper is flagged by the draft hygiene line (`⚠ … one-word author name`,
[[precis-draft-review-help]]) — check the printed article before citing
it.

`create {"path": "paper/edit", "id": "<pa>", "authors": ["<name>"]}` accepts the same tolerant name shapes
`author=` search does, **plus** an optional bracketed ORCID iD per line
— the row grammar `Family, Given Middle [0000-0002-1825-0097]` (the
bracket is optional; an invalid iD is dropped silently and the name is
kept). New or changed rows get `source='human'`. Rows with the same
case-sensitive normalized name and ORCID at the same position keep their
source tier, `verified_at`, and `person_ref_id`. Omitting
`openalex_author_id` on a matching row preserves its stored OpenAlex link.
Inserting a name earlier in the byline rewrites shifted rows that differ
from the authors previously at those positions. The edit
stamps the paper's `human_verified_at` sign-off when at least one author
survives normalization.

## Edit paper metadata — title, venue, year, DOI
## Repair a stub's metadata in place — title, identifiers, venue

Identify the title from the title block after the article start, never chunk 0
of an issue-page PDF. Heed the edit warning when the proposed title or DOI lacks
body support; a multi-article record needs the split route below.

A paper whose metadata is missing (a bad-import stub) can be
unfindable; repair it with `create {"path": "paper/edit", "id": "<slug>", "title": "<title>", "authors": ["<name>"]}`, which rebuilds the card. A title-only stub's *identifier* is
repairable the same way — `create {"path": "paper/edit", "id": "<slug>", "doi": "10.…"}` (or
`arxiv=`) upgrades it in place, so prefer that over minting a second,
DOI-bearing stub and orphaning the first. A *wrong* identifier is removable
the same door — `doi=''` (empty string, not omitted) clears this ref's own
DOI without touching who owns it elsewhere; `arxiv=''` clears likewise.
Both are whole-scheme clears: every row of the scheme goes and the
`cleared_identifiers` marker stops sweeps re-deriving it. When the ref
holds a wrong value *next to* right ones — a merge that left the donor's
ids on the survivor — the surgical door is
`"drop_identifier": {"scheme": "pubmed", "value": "24970080"},
"args_reason": "<why>"` (any scheme but cite_key; the value normalises like the
identifier lookups, so `'PMID:…'` forms work). One row goes, the rest of
the scheme stays, no cleared marker is stamped — instead the pair is
suppressed under `meta.dropped_identifiers`, so enrichment can't re-add
*that* value while a sweep can still land the *correct* one (an explicit
re-add of the same pair lifts it) — and an `identifier_dropped`
ref_event carries
the reason. It refuses with the ref's actual rows when the named pair
isn't held. A row that belongs on *another* live ref moves rather than
drops — `"move_identifier_to": {"scheme": "<scheme>", "value": "<value>",
"to": "<ref>"}, "args_reason": "<why>"` re-homes it (an `identifier_moved` event
on both refs); a ref's own pdf pointer row refuses — the file moves
with `move_pdf_to`, or re-seat the pointer first with `pdf_pointer`.
Where no field spelling can blank a column — `authors=[]` reads as
"set an empty byline" and `year=` has no empty value —
`"clear": ["authors", "year"], "args_reason": "<why>"` is the removal door
(`authors` also drops `meta.authors_source` and every `paper_authors`
row; the cards rebuild; a `metadata_cleared` event carries the
reason). Clearing `authors` has one prerequisite when the paper's
cite_key is byline-derived (it still spells the old byline, e.g.
`smith24a`): the clear refuses — set an explicit `cite_key` first so
citations keep resolving, then clear. A
mis-filed record's year and venue repair the same way — `year=2007`,
`journal='Nature Nanotechnology'` (also `entry_type=`, `abstract=`,
and the locator fields `volume=`/`issue=`/`pages=`/`url=` — the BibTeX
export reads them, so don't stuff them into the `journal=` string). A
book chapter's *container* is three more fields —
`booktitle='IUTAM Symposium on …'` carries the book the chapter sits in
(`journal=` keeps the series or venue name — the exports print "In:
<booktitle>", not the series), `editors=` takes the same name shapes
`authors=` does (an explicit `editors=[]` is a refusal, like
`authors=[]`), and `publisher=` is the book's publisher.

## Re-key a paper's cite_key — aliases and auto re-mints

Re-key a paper with `create {"path": "paper/edit", "id": "pa<N>", "cite_key": "smith24", "args_reason": "<why>"}`, alone (`^[a-z0-9]+$`); `dry_run=True`
previews. A key held by another live ref or kept as another ref's alias
is refused; a `cite_key_changed` ref_event records old → new and the
reason, and the stored PDF moves to the new key's shard
(`pdfs.storage_path` follows — the receipt names a failed move). The
displaced key is re-recorded as a `cite_key_alias` identifier row:
`paper:<old-key>`, slug lookups and draft `@key`/`[cite]` references
still resolve. An alias is *reserved* — it is never minted or re-keyed
onto a different ref, so existing `\cite{<old>}` references can't
silently retarget; a live `cite_key` still outranks an alias at read
time.

Re-keys also happen automatically: a repair that gives a paper on a
*junk* key — `anon\d+`, `user\d+`, `the\d+` mints from empty/garbage
ingest metadata — a real byline/year re-mints a proper key (this `edit`
door on `authors`/`year`, metadata repair, registry resolution, stub
reconcile/merge), reason `auto re-mint after metadata repair`. A
non-junk key is outside this junk-key repair, a still-junk suggestion is skipped,
and a collision lands on a letter suffix — never a steal.

A human `authors=`/`year=` edit on a *byline-derived* key regenerates
it in the same transaction when the new first author or year changes the key
— the `cite_key_changed` event and `cite_key_alias` row behave exactly
as in a manual re-key, so existing `\cite{<old>}` references keep
resolving. Worker-written bylines (`source` other than a human edit)
never re-key.

A registry hit (Crossref/S2) whose title shares zero distinctive words
with the paper's own first-page text (e.g. an SI PDF) is withheld
rather than written: the ref is tagged `paper-meta:title-mismatch`, the
withheld `doi`/`title`/`reason` sit under `meta.registry_mismatch` on
the Meta tab, and the stored DOI is cleared only for the zero-overlap
case. `human_verified_at` is never touched.

ALL-CAPS titles are repaired automatically: for a DOI paper whose
stored title is all caps, the agreeing Crossref title replaces it (old
kept as `meta.title_raw`); `human_verified_at` freezes a title; a
substantively different registry title is left alone. Do not
hand-normalise titles; BibTeX export brace-protects acronym/formula
tokens (`{DFT}`).

## Resolving a duplicate ref
## `already belongs to ref id=N` — what now?
## An identifier collision blocked my edit — how do I fix it?

Two *live* refs holding the same `doi`/`arxiv` is a duplicate-paper pair —
`edit`/`set_ref_identifier` raises `BadInput` rather than silently
stealing the other ref's claim. The fix is `merge_into` (below) — the
error's `next=` line is the paste-ready `dry_run` call — not a retry.

## Fold a confirmed duplicate pair — `merge_into`
## Two live refs are the same paper — how do I merge them?

```python
create {"path": "paper/edit", "id": "pa498282", "merge_into": "pa508953", "args_reason": "same paper, stub vs held twin"}
```

Folds the `id=` loser into the `merge_into` survivor (a `pa<id>` handle,
slug or ref_id) in one transaction: external identifiers, links and bib
holds migrate, a body/PDF the survivor lacks moves over, the loser
retires with a `supersedes` redirect so its handle keeps resolving, and
both sides get ref_events carrying `reason` (required). `dry_run`
previews. A bodiless survivor takes the duplicate's body, `pdf_sha256`
and content ids, so a wanted stub can survive a merge with a bodied twin
— pick the side whose handle/identifiers people use.

A merged paper's `pc<id>` handles redirect to their copies when the body
moves. When both sides hold a body, a handle redirects to the survivor's
same-position, same-text passage. Handles without a match dangle.
`dry_run` counts redirects and pins (anchored links, `meta.source_handle`,
stored groundings, and `pc<id>` tokens in other chunks). The count includes
handles from earlier merges that resolve through the loser. When any pin
exists the write refuses
until you pass `confirm_chunk_pins: True` — the refusal's `next=` line is
the paste-ready call. The preview and acknowledgment count pins targeting
redirecting and dangling handles.

Refuses, naming the fix: a self-merge; a missing `reason`; a loser
already merged (re-point with `redirect_to`, below) or plain-retired
(`retire: False` restores first); a target that isn't live (an
itself-merged target names the chain end to aim at); and a pair that
fails the shared title gate — trigram similarity ≥ 0.85, ≥ 5 distinctive
title tokens, known years within ±1 (a missing year needs near-identical
titles), agreeing first-author family. A title under the token floor
that is *identical* on both sides still merges, but only when both carry
a known year and a matching first author — a refusal names the missing
leg, so `edit` that field on the named record and retry. Below the
waiver's 2-content-token floor (`Editorial`, `In Memoriam`) even an
identical title can't merge this way — the refusal names the human
merge door; `retire` is not a substitute (it folds nothing and leaves
no redirect). On any other gate refusal that is still the same paper,
fix the disagreeing field with `edit` and retry.

## A merged stub resolves to the wrong paper — how do I re-point the redirect?

```python
create {"path": "paper/edit", "id": "pa42495", "redirect_to": "pa2997", "args_reason": "mis-merge gr501446"}
```

A retired/merged ref's `meta.superseded_by` + `supersedes` edge are what
make its handle resolve to the survivor. `redirect_to` moves both in one
transaction, addressed at the tombstone itself (its `pa<id>` handle,
ref_id or slug — dispatch does not follow the redirect for this call).
Refuses a source that isn't a retired merge, a target that isn't live
(itself merged → aim at the chain end it names), and cycles. `reason` is
required and lands in the `redirect_repointed` ref_event with old+new
targets; undo is the same call aimed back at the old target.

## Retire a phantom citation stub or an unwanted uploaded paper

```python
create {"path": "paper/edit", "id": "pa454024", "retire": true, "args_reason": "invented citation, gr509441"}
```

Soft-deletes a stub that should never have been minted; `reason` lands
in a `deleted` ref_event and `retire: False` on the tombstone undoes it
(`restored` event). Refuses anything more than a phantom: body chunks,
an attached PDF, an external identifier, live inbound cites (edges,
`[pa<id>]`/`§<cite_key>` tokens in draft chunks, bib holds), or inbound
`supersedes` (move each tombstone's redirect with `redirect_to` first).
A duplicate of a real record wants a merge instead. `dry_run` previews.

For an unwanted paper that carries body chunks, a PDF, identifiers or
inbound citations, explicitly override those phantom-only checks:

```python
create {"path": "paper/edit", "id": "pa560323", "retire": true, "force": true, "args_reason": "unwanted upload"}
```

A missing or blank `reason` refuses. This sets `retired_at` and records
the reason in a `deleted` ref_event; normal get/search no longer return
the paper. Chunks, stored PDF, identifiers and links stay stored. The
receipt reports the number of inbound links and the undo call:

```python
create {"path": "paper/edit", "id": "pa560323", "retire": false, "args_reason": "undo retirement"}
```

Undo restores the whole ref with its retained content and logs a
`restored` event. Force does not bypass the merged-alias or merge-tombstone
guards, and only modifies `retire=True`. It never purges files or chunks.

The cited-preprint upgrade sweep keeps both records live, tags the preprint
`STATUS:superseded` and links the publication to it with `supersedes`.
Draft bibliographies follow that link. Passage anchors still use the held
preprint text.

The same force door retires a preprint once the corpus holds the
published version of record *with its body* (arXiv, ChemRxiv,
Research Square and kin):

```python
create {"path": "paper/edit", "id": "pa601234", "retire": true, "force": true, "args_reason": "preprint of pa602345, published version held"}
```

Never `merge_into` the pair instead — a preprint and its version of
record differ in title, byline and text, so the merge gates rightly
refuse. Until the published body lands keep both live and point the
preprint at the published ref:

```python
create {"path": "paper/link", "id": "pa601234", "target": "pa602345", "rel": "related-to"}
```

## A ref holds the wrong paper's body — how do I detach or re-home it?

```python
create {"path": "paper/edit", "id": "pa506039", "drop_body": true, "args_reason": "wrong pdf"}
create {"path": "paper/edit", "id": "pa254044", "drop_body": true, "keep_pdf": true, "pdf_sha256": "<sha to keep>", "args_reason": "body is another paper's; re-extract own pdf"}
create {"path": "paper/edit", "id": "pa990", "reextract": true, "args_reason": "garbled extraction of the right pdf"}
create {"path": "paper/edit", "id": "pa1108", "move_body_to": "pa42053", "args_reason": "it's 42053's"}
create {"path": "paper/edit", "id": "pa41", "split_body": {"title": "Companion paper"}, "args_reason": "different work"}
create {"path": "paper/edit", "id": "pa174214", "clear_abstract": true, "args_reason": "junk abstract"}
```

`args_reason` required, `dry_run` previews, one DELETE+INSERT transaction.
Judge the body before you drop it — `"view": "tables"` renders table
chunks as parsed grids and `search {"t": "paper", "chunk_kind": "table"}`
restricts hits to them.
`drop_body` deletes body chunks + embeddings, clears `pdf_sha256` and
content ids, keeps metadata — a live stub, refetchable via `pdf_url`.
Add `'keep_pdf': True` when the ref's own PDF is the right file and only
the body is wrong (e.g. it arrived by a dedup merge): the pointer and its
`pdf_sha256` identifier stay, so `reextract` rebuilds the body from the
stored file, no refetch needed. Attached to several PDFs?
`'pdf_sha256': '<sha>'` names the one to keep — required then; a named
non-pointer sha re-points `refs.pdf_sha256` at it.
`reextract` queues a `paper_reextract` job — the re-ingest door for the
stored pdf: the repair for a bad *extraction* of the right file
(garbled chunks, an old Marker). The door only validates: a missing
file or a ref with no pdf refuses toward `pdf_url`. The job checks the
file's leading pages against the ref's title/DOI, extracts, then swaps
old body for new — the old body survives any failure.
`'pdf_sha256': '<sha>'` rides it with the same naming rule as
`keep_pdf`; the job re-points `refs.pdf_sha256` to it (the ack names
the pending switch). The job is idempotent on
`reextract:<ref>:<sha>` — a repeat call reuses the queued job. The receipt
offers `get {"path": "job/get", "id": "<id>"}` if you can read jobs. Otherwise it asks you
to retry the paper read in a few minutes. The outcome lands on `meta.reextract`, and a
non-extracted verdict (missing file, unreadable, preview,
identity_mismatch) also logs `reextract_failed`.
`move_body_to` gives body, pdf and content ids to a live ref holding
zero body chunks and no pdf (refuses otherwise: `drop_body`/
`merge_into`); the donor ends a live stub — except a
merge tombstone, which may hand its leftover body to ITS OWN survivor
while that survivor holds no body chunks and no pdf (every other
tombstone move refuses).
`split_body` mints a NEW ref from the dict
(`title` required) and moves the body onto it; a held DOI refuses
naming its ref — the move case. `clear_abstract` drops `meta.abstract`
+ the `card_abstract` chunk and rebuilds `card_combined`; blank
`abstract=''` refuses and points at it. Writes log `body_dropped`/
`body_moved`/`body_split`/`abstract_cleared` ref_events; chunk links
re-point on move/split, count on drop.

Each door's `dry_run` ends with an `undo:` line naming the export to
take first: `get {"path": "paper/get", "id": "<pa>", "view": "ops"}` dumps the ref's stored state —
ref row, identifiers, tags, links (with chunk ords) and every chunk —
as a fenced `precis-paper-dump/1` block, paged by
`"page": "<N>", "page_size": "<K>"` (default 100, cap 500, 0 = the rest;
concatenate the slices' `chunks` arrays).

## A stored PDF sits on the wrong ref — how do I move it?

```python
create {"path": "paper/edit", "id": "pa506039", "move_pdf_to": "pa42053", "args_reason": "the file is 42053's"}
```

`move_pdf_to` re-homes the sha a *bodiless* donor holds — a donor
still holding a body refuses toward `move_body_to`, because body and
pdf move together there. The target must be live, bodiless and
pdf-less — a body present points at `drop_body`, a pdf already held
at `reextract`. `'pdf_sha256': '<sha>'` names the file when the donor
is attached to several.

Before anything moves the file is identity-checked against the
*target's* title/DOI — the same gate `paper_pull`/`paper_reextract`
run — from the donor's stored page-1-3 chunk text when it exists (a
re-ingested donor keeps them as history), else by a `pdf_attach` job
that reads the file's leading pages. `mismatch`
refuses with the detail line; `unchecked` (the target has neither
title words nor a DOI) refuses toward fixing the target's metadata
first. On `doi`/`title` the write lands in one transaction — the
donor's pointer clears, the `pdf_sha256` identifier row re-homes,
`pdf_moved` ref_events journal on both refs — and `paper_reextract` is
queued so the moved file becomes the target's body. When the move queues
an identity check, the receipt offers `get {"path": "job/get", "id": "<id>"}` if you can
read jobs. Otherwise it asks you to retry the paper read in a few minutes.
The outcome lands on `meta.pdf_attach` and a
failure also logs `pdf_attach_failed`.

## Adopt an orphaned PDF the corpus still holds

```python
create {"path": "paper/edit", "id": "pa42053", "attach_pdf": "<sha>", "args_reason": "drop_body left it orphaned"}
```

`attach_pdf` adopts a `pdfs` row no live ref owns — the orphan a plain
`drop_body` leaves behind. A sha a live ref owns refuses naming the
owner (that is the `move_pdf_to` case), and a sha with no `pdfs` row
refuses toward `pdf_url` — attach adopts a stored file, it does not
fetch one. The target must be live, bodiless and pdf-less, same as a
move target.

The identity gate always runs as a `pdf_attach` job — an orphan sha
has no donor chunks to judge against here, so the file's leading pages
are read and checked against the target's title/DOI
(a `mismatch`/`unchecked` verdict fails the job — `unchecked` wants
the target's metadata fixed first). On a
`doi`/`title` verdict the job sets the pointer, re-homes the
`pdf_sha256` identifier row, journals `pdf_moved` and queues
`paper_reextract` so the adopted file becomes the target's body. The receipt
offers `get {"path": "job/get", "id": "<id>"}` if you can read jobs. Otherwise it asks you
to retry the paper read in a few minutes. The outcome lands on `meta.pdf_attach` and a
failure also logs `pdf_attach_failed`.

## The pdf pointer names the wrong file — how do I re-seat it?

```python
create {"path": "paper/edit", "id": "pa549144", "pdf_pointer": "93f1…", "args_reason": "pointer names the donor's pdf; body is the other work's"}
```

`pdf_pointer` sets `refs.pdf_sha256` to another `pdf_sha256` identifier
the **same ref already carries** — nothing else changes: the body
stays, no re-extract is queued, and the old pointer's identifier row
stays as an ordinary row `move_identifier_to` can then re-home.
`pdf_pages` clears (the stored span was measured on the old file's
extraction). The case it exists for: a `split_body` or merge left the
pointer on a file that isn't the body's — `move_identifier_to` refuses
the pointer row ("moves with the file") and `move_pdf_to` refuses a
donor still holding a body. Refusals: a sha the ref's own
`pdf_sha256` identifier rows don't claim (`attach_pdf` adopts a corpus
orphan instead), and a held sha with no `pdfs` row — the pointer
would dangle. Naming the current pointer is a no-change ack; a
`pdf_repointed` ref_event carries the reason. `dry_run` previews.

## Undo a body door — restore a ref from its dump

```python
create {"path": "paper/put", "id": "pa174214", "restore": {"window": 1}, "reason": "undo drop_body gr513878"}
```

The write half of `view='ops'`: send the dump's slices back **in window
order**, one `put` per slice (the block a `view='ops'` page yields).
`reason` required, `dry_run` previews, one transaction per slice; each
lands a `paper_restore_slice` ref_event, the completing slice a
`paper_restored`.

**Target** (`args['target']`, default `'same'`): the dump's own
`ref_id`. Bodiless or card-only → rebuilt in place; retired → restored
and un-retired — but the un-retire lands only on the *completing*
slice, so a half-restored retired ref stays retired (a merge tombstone
refuses, naming the survivor); gone →
minted fresh under the dump's cite_key, as with `target='new'`, which
always mints — `args['handle']` picks the slug when the cite_key is
taken (the refusal's `next=` suggests a free one). A mint lands
*retired* too and un-retires at completion, so a half-restored copy
never reads as live. A minted copy
carries the dump's byline, tags and retraction state; its bib entries
are not carried (the ack lists them). A body ord that
*differs* from the dump refuses toward `drop_body` first; an intact
body missing only a card (`clear_abstract`'s shape) restores through —
chunks are INSERT-only, identical ords keep, cards swap DELETE+INSERT.

**Identity** is checked before the first write: a dumped identifier
owned by another *live* ref refuses with `next=`/`options` pointing at
the owner (merge it, or retire it first); on `target='new'` that same
identifier is instead skipped and listed in the ack — a copy cannot
hold the original's identifiers. A retired owner's row is
reclaimed; on `'same'` the dumped cite_key is skipped when the ref was
renamed after the dump (one live slug per ref);
`pdf_sha256`/`content_hash` land only while the `pdfs` row
exists. Between slices the frontier lives on the target's
`meta.restore`, so a resend is idempotent and an out-of-order slice
refuses naming the expected window. The last slice recomputes
`body_sha` over the stored rows and rewrites the link lists, remapping
chunk anchors through `(ref, ord)` — a link whose far end is retired or
missing is skipped and listed in the ack. Embeddings, keywords and
summaries stay NULL for the worker pass, as after ingest.

**Abort** an in-flight restore — abandoned, or the source was
re-exported under a new `body_sha` (that resend refuses naming this
door):

```python
create {"path": "paper/put", "id": "pa174214", "restore_abort": true, "reason": "dump went stale"}
```

Clears `meta.restore` so a fresh slice 0 can start over *and* deletes
the chunk rows the run inserted — nothing half-restored stays behind.
Chunks that predate the restore stay, and a retired (or just-minted)
target stays retired. `dry_run` previews the counts.

`get {"path": "paper/get", "id": "<pa>", "view": "pdf_link"}` is the way a held PDF leaves the corpus:
it returns a signed `GET /files/pdf/<sha>?t=<token>` URL (sha, byte
size and page count, expiry, and the `curl` line), never the bytes.
The link is reusable until it expires — `"ttl_s": "<N>"` (default
600 s, cap 3600 s). A ref with no PDF refuses and points at
`pdf_url`. When the deployment's web origin is unset the view refuses
naming the missing setting (`PRECIS_WEB_BASE_URL`) — an operator fix
(`precis secret set PRECIS_WEB_BASE_URL` or /secrets), not something
the caller can route around.

## A worker stamped a paper as done/failed — how do I re-run it?

```python
create {"path": "paper/edit", "id": [101, 102, 103], "clear_stamp": "s2_enriched_at"}
```

Some worker passes stamp a converged/skip key into `refs.meta` and stop
re-claiming the paper; removing the stamp re-opens it. `id=` takes one
ref or a list; the ack reports, per key, refs cleared vs already clear,
each cleared ref getting a `metadata_edited` ref_event. `dry_run`
previews.

Only allow-listed retry stamps clear — `s2_enriched_at`, `s2_enrich_failed`,
`llm_band_failures`, `openalex` — anything else is refused naming the
allowed set. There is no generic `refs.meta` delete door, and
`clear_stamp` combines with no other edit field.

## I found a legal PDF for a body-less stub — how do I attach it?

```python
create {"path": "paper/put", "id": "smith2023", "pdf_url": "https://host/paper.pdf"}
```

Queues a `paper_pull` job: a worker fetches the URL (SSRF-guarded, 50 MB cap,
`%PDF` required) and drops it in the ingest inbox with a sidecar naming this
stub (`source='agent_url'`, `url`), so the normal ingest attaches the body.
Accepted targets: a body-less stub; a sha-less paper whose body came from
markup (the file folds attach-only, keeping the body); a bodiless paper
holding a preview PDF; a paper whose body came
from a short held preview (at most 2 pages, article entry type), taking a
fuller public copy; or a paper whose held PDF has a page-coverage mismatch
recorded in `meta.needs_refinement`. Other targets refuse up front.

The preview replacement is hash-pinned and growth-checked (gr715554). The
pull records `meta.pdf_preview_refetch` — `from` the held preview's sha,
`to` the new file's, plus the `url` and `at` — and the fold replaces the
body only when the new extraction is larger than the old one: a
`body_replaced` ref_event journals both hashes and both chunk counts, the
outgoing preview's PDF stays reachable as a `pdf_sha256` identifier alias
on the ref, and the folded paper keeps the new URL as `meta.source_url`.
A replacement whose extraction does not grow the body is declined
(`body_replace_declined`, chunk counts in the payload) — the old body and
preview stay. The replacing PDF must also pass the identity gate and
exceed 2 pages, and unlike a plain stub drop its identity may not be
`unchecked`: `preview_suspected` fires when any of that fails.

Outcome: `meta.paper_pull` (`dropped` / `failed` + `reason`). Use
it after `fetch_oa` failed and you know a legal open copy (repository, author
page, preprint); `fetch_oa` already covers OA via DOI. Shadow libraries
(Sci-Hub, LibGen, Z-Library, Anna's Archive and kin) are refused at put time
and again after redirects: `blocked_host`. Before anything is dropped the PDF
must name the stub (its DOI, or >= 80% of its title words in the first three
pages) and an article must exceed 2 pages: `identity_mismatch` means the URL
is another paper (check the title it quotes), `preview_suspected` means a
publisher preview (find the full text elsewhere); `identity_unchecked` on a
`dropped` record means the stub had no usable title or DOI, so check the
folded body yourself. The folded paper keeps the URL as `meta.source_url`.

## Repair a paper flagged as needing refinement

`meta.needs_refinement` records the held `pdf_sha256`, its `pdf_page_count`,
and the zero-based `last_body_page` that exceeds its coverage. Treat tables
from that extraction as untrusted until repaired. When using the paper,
verify the source version and submit a complete legal copy via `pdf_url`.
The pull requires confirmed identity and enough pages to include
`last_body_page`. An undersized replacement fails with `incomplete_pdf`.

Wait for ingest to attach the new `pdf_sha256` identifier as an alias. This
keeps the existing body and canonical PDF in place. Use the replacement
SHA recorded as `meta.paper_pull.sha256` in the re-extraction request.

```python
create {"path": "paper/edit", "id": "pa990", "reextract": true, "pdf_sha256": "<replacement sha>", "args_reason": "repair PDF page coverage mismatch"}
```

Successful repair promotes the replacement PDF, swaps in its body,
clears `meta.needs_refinement`, and saves independent page-image table
readings in `meta.table_vision_readings` with PDF SHA, page index,
extractor, version, and model. Review `get {"path": "paper/get", "id": "<id>", "view": "dependants"}`
after repair and update affected work. Supersede any affected signed finding
with a new finding.

No legal copy to fetch at all — every leg of the daily fetch failed
(no open version, publisher 403, body-less markup)? Re-queueing does
nothing: get the PDF from the person. Two routes, picked by what your
client can do:

- **No HTTP client that can POST a file** (a chat client, say): have
  the person host the file anywhere they can serve a URL, and attach
  it with `pdf_url` (above) — the worker fetches it. Nothing else is
  needed from you.
- **A client that can POST a file**: mint a single-use upload link,
  POST the file to it, then attach the sha256 the POST answers:

```python
create {"path": "paper/put", "id": "smith2023", "pdf_upload_link": true}
create {"path": "paper/put", "id": "smith2023", "pdf_upload": "<sha256>", "reason": "person supplied the PDF"}
```

Both doors refuse naming the missing setting when the deployment's
web origin is unset (`PRECIS_WEB_BASE_URL`) — an operator fix, not a
caller route; the `pdf_url` route above works meanwhile.

The same identity gate as `pdf_url` applies before the file folds in.
The link works for a paper that still needs a PDF or a body (sha-less
or bodiless ref). A paper that already has a body — a thin
publisher-preview body counts — refuses; clear the body first, then
upload:

```python
create {"path": "paper/edit", "id": "pa123", "drop_body": true, "args_reason": "preview body; uploaded full text replaces it"}
```

## A datasheet/manual was ingested as a paper — how do I convert it?

```python
create {"path": "paper/edit", "id": "pa1429", "convert_to": "datasheet", "args_reason": "it's a datasheet"}
create {"path": "paper/edit", "id": "pa2494", "convert_to": "datasheet", "subtype": "reference-manual", "args_reason": "ref manual"}
create {"path": "paper/edit", "id": "pa1003", "convert_to": "datasheet", "subtype": "app-note", "args_reason": "AN175", "dry_run": true}
```

`refs.kind` flips; every ref-keyed row follows untouched — body chunks,
embeddings, links (incl. chunk-anchored), identifiers, the pdf pointer
and authors. Paper-only ref tags (categorizer axes + `DREAM:`) are
stripped; open tags and `SRC:`/`CACHE:` stay. `meta.subtype` (default
`'datasheet'`; `app-note` / `errata` / `reference-manual`) + a
`converted_from_kind` stamp are written; a `converted` ref_event logs.
Trust: a v0 row keeps its stamp; a v1 ref is restamped
`<caller origin>/hunch` by the trust guard (kind is semantic).
`dry_run` reports per-table counts, the stripped tags and the v1
restamp — writes nothing. Refuses
a retired/merged ref, an SI record, a paper with live SI children, and
links whose relation's endpoint-kind constraint excludes `'datasheet'`.
`pa<id>`/`pc<chunk>` keep resolving via the converted_from_kind
redirect — the record also answers `da<id>` and the same cite_key slug
under `get {"path": "datasheet/get", "id": "<id>"}`.

## See also

- [[precis-datasheet-help]] — read datasheets for PCB design
- [[precis-paper-help]] — find, read, cite papers
- [[precis-stubs-help]] — the acquisition backlog (papers we still need)
- [[precis-author-discovery-help]] — author-network discovery over the corpus
- [[precis-check-source-help]] — find a citation, read surrounds, judge support
- [[precis-doi-resolution]] — identifier lookup and resolution
