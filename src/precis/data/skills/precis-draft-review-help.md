---
id: precis-draft-review-help
family: drafting
title: precis — editing, reviewing and auditing a draft
summary: the review side of a draft — chunk edits and sign-off (review=/verdict=/authoring=), retire modes, hygiene + the uncited-gap finder, and how to steer prose vs correct an unsupported claim
answers:
  - how do I edit, review or retire a draft chunk?
  - how do I check a draft for undefined abbreviations, unresolved or drifted citations?
  - how do I steer someone's draft prose vs fix a wrong claim myself?
applies-to: draft/get, draft/put, draft/edit, draft/delete
status: active
tags: [drafting]
kinds: [draft]
---

# precis-draft-review-help — edit, review, audit a draft

The change side of a draft once content exists — authoring
(create, sections, prose) lives in [[precis-draft-help]]; lookup
tables in [[precis-draft-reference-help]].

## Edit, review & retire a chunk

```python
create {"path": "draft/edit", "id": "dc12", "text": "Nanoscale transistors, defined as …"}  # whole-chunk rewrite
create {"path": "draft/edit", "id": "dc12", "find": "60°C", "text": "65°C"}  # find= implies find-replace
create {"path": "draft/edit", "id": "dc12", "text": "… big rewrite …", "dry_run": true}  # PREVIEW the diff, write nothing
create {"path": "draft/edit", "id": "dc12", "review": "human", "verdict": "needs-rework"}  # record a sign-off
create {"path": "draft/edit", "id": "nanotrans", "authoring": "on"}  # let review personas author fixes inline
destroy {"path": "draft/delete", "id": "dc12"}  # retire a chunk (soft — text survives; restore = re-put)
destroy {"path": "draft/delete", "id": "dc20", "mode": "promote"}  # remove heading, keep contents (lift to parent)
destroy {"path": "draft/delete", "id": "dc20", "mode": "cascade"}  # delete heading AND its contents
destroy {"path": "draft/delete", "id": "nanotrans"}  # ref-level id → soft-delete the WHOLE draft
# reason= records why (a 'deleted' ref_events row / the chunk's retire event)
destroy {"path": "draft/delete", "id": "dc12", "reason": "superseded by dc45"}
```

Chunk edits take the **bare** `dc<id>` — not the `'<slug>~dc<N>'`
selector form `draft/get` accepts, and not the draft slug (a slug `id=` is
reserved for draft-level ops like `title=`/`authoring=`/`meta=`). A
misaddressed call is refused and the error's `options:` list the
draft's live `dc` handles to paste.

Every text edit's ack ends with `sha:<12>`, the sha of the text that
landed. Pass it as `base_sha=` on the next edit to chain without a
re-read; a stale sha is refused.

`find=` is located **literally**; every occurrence is swapped for
`text=` (pass `text=''` to delete a span). If `find=` isn't present the
edit is **refused**, chunk untouched. `dry_run=True` gives a unified
diff; `dry_run='full'` shows the whole post-edit chunk. (For a regex
substitution across a whole section, use the `sub` argument of `draft/edit` — see
[[precis-draft-reference-help]].)

## Review sign-off, authoring & retired chunks

`review=` names the checker (`'human'` is the single human identity; an
automated checker like `'cites'`/`'flow'` records the same way from a
worker). `verdict=` free text, default `'approved'`. Upsert keyed on
`(chunk_id, checker)` — metadata only, no re-embed; a later text edit
makes the chunk "dirty" for that checker again. Web reader's ✓ gutter
button drives this; no un-review verb — re-review overwrites the prior
row. `authoring=` is a per-document flag, default off — on, the
`cites`/`structure` review personas edit the draft inline (mint a
grounded citation, extend/add a chunk stamped
`authored_by='review:<persona>'`) instead of only filing a change-request
todo, whenever they can ground the fix; `flow`/`adversarial` never
author regardless. Web reader toolbar carries the same switch.

A heading with children requires `mode` on `draft/delete` — `promote` (keep
contents) or `cascade` (delete the section) — no default for that
destructive choice. Retired chunks drop out of the document but their
history (and any anchor to them) survives; you cannot delete the last
live chunk — a draft is never empty.

A retired chunk still reads by its own `dc<id>`: the get marks it
`⚠ RETIRED`, shows the stored text, names the `retired` event that
took it out (a cascade logs it on the subtree root, so a descendant
names its ancestor), and prints a recipe to re-`draft/put` the text.
Run the puts in order. Each `restored_dc…` variable stands for the
new handle in that put's acknowledgment. Child puts use those handles
to rebuild their original section or list. If you read a child first,
follow the pointer to its retired parent. A cascade recipe includes only
the chunks retired by that event.

`draft/delete` reads its granularity off the id: a chunk address (`dc<id>`)
retires that chunk, a **ref-level** id (the slug, or the
numeric ref id) soft-deletes the **whole document** — ref plus every
chunk, one transaction, recoverable. The owning project todo is left
intact: that deletes the document, not the project.

## Replace a block's own content

```python
create {"path": "draft/edit", "id": "dc12", "mode": "replace-content", "text": "# Renamed\n\nNew intro.\n\n- a\n- b"}
#  — rewrite a SECTION's own content (heading text + its direct body up to
#    the first child heading); subsections keep their ids
```

`create {"path": "draft/edit", "id": "<block>", "mode": "replace-content", "text": "<markdown>"}` is the
one-call section rewrite: on a **heading** it swaps the heading's *own*
content — the heading text plus its direct body (the paragraphs, lists
and other non-heading children up to the first child heading) — while
every child subsection keeps its `dc<id>` and its contents. On a
**leaf** chunk it rewrites that chunk's text in place (same as `text=`
alone). `id=` also takes `'<slug>~<heading>'`; an ambiguous title
refuses naming the candidate handles. A first line that is a markdown
heading (`# …`) replaces the heading's text — kept otherwise; the rest
parses like `draft/put` (blank-line blocks, a bullet block becomes a list).
The heading chunk keeps its id — but the replaced body chunks are
retired and re-inserted as **new** chunks, so `[dc<id>]` cross-refs
into the old body die (the ack says so). `base_sha=` guards the whole
span at once: a heading's read shows it as `span-sha:` next to `sha:`
(a leaf's is just its `sha:`), and the ack returns the new one for
chained edits. `dry_run=` runs the same refusals, then diffs the old
span against the new markdown — a kept heading shows as context, not a
deletion. Two refusals: a registry home heading (Glossary/Parts — its
`term` children are managed data, not body prose; edit them directly),
and a body run holding a chunk markdown can't recreate (figure, table,
term…) — the error names each `dc<id>`; edit them by their own handles
or move them out of the block first.

## Audit the draft — hygiene checks & the gap-finder

Before export, runtime flags undefined abbreviations, hand-written
abbreviation definitions (`⚠ hand-written abbreviation definition(s): …` —
a `Long form (SHORT)` in prose where `SHORT` is already a glossary term;
export expands the first use itself, so the authored definition prints
doubled — write the short alone), unresolved citations
(cite grounded `[fi<id>]` hubs, not papers), and **drifted cites**: a hub's
claim changed after the passage was written. Its old `pub_id` remains an
alias, so the warning quotes old/new text. Rewrite the citing chunk to re-pin;
other edits do not clear it. Drift blocks export; pre-version-pin cites are
unknown, not drift. No bibliography footer is needed. The same view names
cited papers whose *record* can't print a full reference — missing authors,
year or venue, each flagged with what's absent (a DOI-bearing byline gap
shows under the author-source line instead when that line reports it, since
the enrich pass repairs it; a human-verified or Crossref-sourced record with
an empty byline is flagged here; software/dataset records are venue-exempt,
including legacy records with only an entry type). The check skips volume,
pages and article number because those locators vary by publication format.
The same view also names cited papers whose byline holds a **one-word author
name** (`⚠ … one-word author name: <slug> (<name>)`): a reference list must
follow the printed article, and a single-token name usually means a lost
surname — a mononymic ORCID profile or lookup tier written over the printed
name (gr732612) — though a genuine mononym is possible, so it's a human
check against the printed article, not an auto-repair. Repair on the record
with `create {"path": "paper/edit", "id": "<id>"}` — `authors=[…]` / `year=` / `journal=`, or a
chapter's `booktitle=` + `editors=` + `publisher=`
([[precis-paper-ref-help]]). The same view also flags **dead or merged
chunk pins**: a `[fi<id>>pc<id>]` pin or bare `[pc<id>]` cite whose chunk
vanished under a paper merge's id re-mint shows as `⚠ … dead chunk
pin(s)` (nothing resolves it — re-ground the sentence and pin a live
`pc<id>`) or `⚠ … merged chunk pin(s)` (the old handle still redirects
through `chunk_supersede` — re-pin the new handle it names). Start with the outline
(`get {"path": "draft/get", "id": "<id>"}`); its hygiene footer shows up to 8 items per list.
For complete lists without the body, use
`get {"path": "draft/get", "id": "<id>", "view": "hygiene"}`.

**Missed a source?** `get {"path": "draft/get", "id": "<scope>", "view": "backfill"}`
sweeps the corpus for relevant-but-**uncited** papers and assembles an
eyes workspace around the candidates — semantic + citation-graph recall,
deduped against everything the draft already cites (including the
supporting papers behind every cited `[fi<id>]` claim hub, so a hub's
own evidence never resurfaces as a false gap). `id=` is a `dc<id>`
section (full per-candidate detail) or a draft slug (a slimmer roll-up).
A topic-precision gate keeps candidates on-domain when the cited papers
carry `topic:` tags — a no-op when they don't. Text-driven — it programs
its own recall from the section's own keywords. For a query *you* phrase
("what does the corpus say about X that this draft hasn't already
grounded?"), use `search {"q": "<q>", "uncited": "<draft>"}` instead — the same
already-cited closure, applied to a hand-typed search. See
`precis-search-help`.

**Some drafts are machine-owned and refuse your edits.** A draft linked
`dossier-of` (a quest's dossier, [[precis-quest-help]]) or `paper-of` is
written by the process that owns it; `draft/put`/`draft/edit`/`draft/delete` on one raises
`Unsupported`. Read it freely — if such a draft looks wrong, the fix
belongs in the process that writes it, not in the document.

## Steer prose changes; correct unsupported claims directly

Prose craft (structure, diction, LLM tells to avoid) lives in
[[precis-write-paper-help]]. Here, steering:

**Steer for craft; correct directly for evidence.** A claim a held
source contradicts is a defect, not authorial intent — reword it to what
the source states (or delete an unsupported quantity; write both when two
held sources disagree), cite the `[fi<id>]` hub grounded on the passage
you read, and never substitute a number you did not read in a source.
Taste-level changes — voice, structure, framing — you steer instead:

```python
create {"path": "draft/edit", "id": "nanotrans", "meta": {"workspace": {"brief": "…updated brief…"}}}
create {"path": "todo/put", "parent_id": "<project>", "text": "tighten this paragraph", "meta": {"anchor": "dc12"}}        # a change request, anchored
create {"path": "draft/link", "id": "dc12", "rel": "derived-from", "target": "memory:me7x2"}  # provenance
```

To propose a rewrite for someone else, put it in `meta.proposed_text` on
that anchored todo; `get {"path": "draft/get", "id": "dc12", "view": "proposals"}` diffs each open
one. Nothing applies it: the reviewer runs an ordinary `draft/edit`, then
closes the todo.

An anchored change-request `todo` flows through the normal todo tree →
dispatch → jobs. **Can't complete one? Ask clearly**, naming chunks by
`dc<id>` (drafts have no numeric "chunk 0"): `ask-user: '"remove this
para" is anchored at dc5; did you mean dc5 or dc12?'`. The ask shows on
the draft block as a 🔔.

## See also

- [[precis-draft-help]] — author a living document: create, search, write.
- [[precis-draft-reference-help]] — the lookup tables (verbs, views, params).
- [[precis-write-paper-help]] — prose craft: structure, diction, LLM tells.
- [[precis-draft-export-help]] — LaTeX/PDF/Word/reMarkable export.
