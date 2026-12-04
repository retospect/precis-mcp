---
id: precis-check-source-help
family: evidence
title: precis — find a passage, read its surrounds, check it supports the point
summary: reader-side source-checking — locate the passage by chunk handle, read its local context (extent='fisheye', then the center and needed neighbours in full via get/~A..B), judge whether it actually supports the claim, then ground a finding hub on it and cite the hub [fi<id>]
answers:
  - how do I find the passage in a paper that backs a claim I want to cite?
  - how do I read the context around a chunk before citing it?
  - how do I judge whether a quote actually supports the claim I'm making?
  - how is reviewing someone else's citation different from finding my own?
applies-to: paper/get, search t="paper", drafting prose, finding/put
status: active
tags: [drafting]
kinds: [paper, finding]
---

# precis-check-source-help — does the source actually support the point?

Before you cite a passage — or when you're reviewing one someone else
cited — you do three things: **find** the passage, **read its
surrounds**, and **judge** whether it really supports the claim. Then
you ground a finding hub on it and cite the hub `[fi<id>]` — the
chunk is never the cite. This is the reader side; the write side (hub
search → mint → adversarial check → cite) is [[precis-citation-help]].

The failure this prevents: a quote that looks supportive in isolation
but is hedged, negated, or about a different system once you read the
sentence before and after it. A citation that survives this check
survives review.

## How do I find a citation / the passage that backs a claim?
## Where in this paper does it say X?
## Locate the supporting sentence for my claim

Scope the search to the one paper and query the claim:

```python
search {"t": "paper", "q": "Faradaic efficiency CO2 reduction", "scope": "<slug>"}
search {"t": "paper", "q": "<distinctive phrase from claim>", "scope": "<slug>", "page_size": 10}
```

Restricted to that paper's blocks (mechanics: `precis-search-help`).
Each hit is a chunk handle `pc<chunk_id>` — that's your anchor. Rare tokens
(a compound name, a number, a DOI) rank high, so quote the most
distinctive phrase from the claim. No paper in mind yet? Drop `scope=`
to search the whole corpus, or see [[precis-paper-help]].

**Before concluding "the paper does not say X"**: one literal phrase
missing is not absence. Search every paper behind the hub plus its SI;
the acronym and its expansion both ways ("STS" / "scanning tunnelling
spectroscopy"); split phrasings ("scanning tunnelling microscopy (STM)
and spectroscopy (STS)" has no "tunnelling spectroscopy"); and
figure/table captions, where methods often live. Record the patterns
searched next to the conclusion.

## How do I check a chunk's surrounds / read the context around it?
## Read the sentences before and after a passage
## Get the surrounding paragraphs of a chunk

**This is the step most agents miss.** A search hit is one block; the
claim's real meaning lives in the blocks around it. You already hold
the anchor — start the local context straight from the chunk handle:

```python
get {"path": "paper/get", "id": "pc7"}  # the hit itself, one block
get {"path": "paper/get", "id": "pc7", "extent": "fisheye"}  # the hit in context: verbatim (≤4,000 chars) + neighbours previewed
get {"path": "paper/get", "id": "<slug>~5..9"}  # blocks 5–9: the hit + its surrounds IN FULL
get {"path": "paper/get", "id": "<slug>~38"}  # a single block by position
```

`extent='fisheye'` renders the chunk inside its cluster — the block
verbatim up to a ~4,000-char cap, its neighbours as one-line previews,
the rest of the paper as a map. It is the orientation read, not the
evidence read: fetch every block you will judge support from **in
full**, center included, with `get {"path": "paper/get", "id": "pc<id>"}` or the `~A..B` **range
selector** — *not* `view='chunks'`, *not* `"chunk_range": "<chunk_range>"`
(those don't exist). A center ending in `…` with a
`… cut: <shown> of <total> chars — full body: …` tail is a long block's
head, not the block; previews and keywords only pick which neighbours
to pull. None of it is citation-grade until the full text is in hand.

The hit's own output already names its position — each `#` header and
search excerpt prints `pc<id> ~<ord>`. When you need the
whole-document map anyway (where this section sits, what else the
paper holds), the TOC is the fallback:

```python
get {"path": "paper/get", "id": "<slug>", "view": "toc"}  # the whole-paper map
get {"path": "paper/get", "id": "<slug>~63..89"}  # drill a range it names
get {"path": "paper/get", "id": "<slug>~63..89", "view": "toc"}  # sub-TOC of a range
```

Read a few blocks on each side. You're checking for a leading
"however", a "we did *not* observe", a different sample or condition,
or a hedge ("approximately", "under idealised assumptions") that the
isolated sentence hid.

## Does this passage actually support my point?
## Judge whether the quote backs the claim

Hold the passage to the claim and ask:

1. **Polarity** — does it *affirm* the claim, or qualify/negate it?
   A "however" or "in contrast to" before the quote flips its meaning.
2. **Scope match** — same system, conditions, units, sample? "12% FE"
   for a different electrode/electrolyte is a *different* finding, not
   support.
3. **Numbers match** — a "12%" claim needs "12%" (or "twelve percent")
   in the source. "An improvement was noted" does **not** support a
   numeric claim — that's a hallucinated citation. Reject it.
4. **Strength** — does the source hedge ("suggests", "may indicate")
   more than the claim asserts? Match the claim's strength to the
   source's.

If it holds → cite it inline (next section). If it doesn't → keep
looking (another chunk, another paper), or, for an empirical claim
worth chasing to its origin, register a `finding` and cite it
`[fi<id>]` meanwhile ([[precis-finding-help]]). Don't cite a passage
that only "looks similar" — pull it and read it.

**A fifth check: is this passage the source, or hearsay?** A hit in a
review's summary, a related-work section, or an introduction citing
someone else's result supports the point but isn't *the* source. For a
finding — a value, an effect, a first, or anything the sentence
attributes to a group — walk back to the paper that actually did the
work ([[precis-cite-paper-help]]'s primary-source policy); a hanging
claim beats a hearsay cite. For background and definitions a review is
acceptable, though the primary is still preferred.

**The passage is where you found it, not the whole test.** Support is
judged against the paper's full text, and passages may combine: one
carries the method, another the number. Polarity is its own check —
see [[precis-review-citation-faithfulness]] for the full rule.

## I confirmed the passage supports the claim — now what?
## Ground a hub on the chunk, cite the hub

The verified chunk is a hub's **grounding**, never the cite itself.
Search for a hub that asserts the claim, attach the chunk to it or mint
one on it, run the adversarial check, then write the hub's handle:

```python
search {"t": "finding", "q": "<the claim>", "status": "*", "mode": "semantic"}
create {"path": "finding/link", "id": "fi<id>", "rel": "corroborates", "target": "pc7"}  # hub exists
create {"path": "finding/put", "title": "<one self-contained claim sentence>", "supporters": [{"paper": "pa<id>", "source_handle": "pc7"}]}  # no hub yet
```

```text
Aqueous synthesis yields higher quantum yields than hot-injection [fi41].
```

The `source_handle` is the chunk you just read and verified — copy it
from the search / get output, never construct it. Export resolves each
`[fi<id>]` → its originator paper(s) and emits one bibliography entry
per paper; you never type LaTeX citation commands. The full procedure,
including the adversarial search: [[precis-citation-help]].

## Triage excerpts are not citation-grade

Search results carry short `excerpt @ ~N:` sub-lines picked for triage
— they help you decide whether to drill in, but they are clipped. Never
judge support from the excerpt: fetch the full chunk (`get {"path": "paper/get", "id": "pc<id>"}`
or a `~A..B` range; a `…`-cut `extent='fisheye'` center is its head, not
the block) and read it before you cite.

## Reviewing someone else's citation (the faithfulness check)

Checking that each inline `[fi<id>]` in a manuscript resolves to a
hub whose grounding chunks support the claim it sits beside is the same skill at
scale — one finding per unsupported or dangling handle. That review
pass is [[precis-review-citation-faithfulness]].

## See also

- [[precis-citation-help]] — write side: hub search → mint → adversarial check → `[fi<id>]` cite.
- [[precis-cite-paper-help]] — the cite-a-paper router.
- [[precis-paper-help]] — `~A..B` grammar, TOC, scoped search.
- [[precis-finding-help]] — chase a claim to its primary source.
- [[precis-review-citation-faithfulness]] — batch faithfulness review.
- [[precis-search-help]] — search mechanics, excerpt vs chunk.
