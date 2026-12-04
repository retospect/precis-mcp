---
id: precis-draft-citegap-help
family: drafting
title: precis — cite-gap audit between classifier-relevant papers and what a draft cites
summary: view='cite-gap' on a draft lists live papers/patents the classifier tagged with categories the draft covers but that the draft does not cite, ranked confidence × recency × corpus support with a suggested section; coverage is meta.covers or derived from tags and cited-paper topics; a considered-and-rejected candidate gets an off-topic-for verdict via cite_gap_dismiss and stops reappearing
answers:
  - how does a draft find papers the classifier marked relevant that it has not cited yet?
  - how do I declare which classifier categories a draft or a section covers?
  - how do I stop a rejected paper from reappearing in the cite-gap list?
applies-to: draft/get, draft/put, draft/edit
status: active
tags: [drafting]
kinds: [draft]
---

# precis-draft-citegap-help — audit classifier coverage

Newly ingested papers reach drafts without events: a paper is ingested,
classified against the topic taxonomy, and every draft covering those
categories sees it on its next cite-gap audit. The gap is between what
the classifier marks relevant and what the draft actually cites.

## Ask for the gap — view='cite-gap'

```python
get {"path": "draft/get", "id": "<slug>", "view": "cite-gap"}
```

Lists live papers/patents tagged with categories the draft covers but
that the draft does not cite — ranked classifier confidence × recency ×
corpus support count, each with the section whose coverage match is
strongest suggested as its home. Use `"page": 2, "page_size": 25`
to read the next page. Bracket citations include paper passages and
sources cited through finding hubs.

## Declare coverage — meta.covers

Coverage is the set of taxonomy slugs the draft claims. Declare it, or
let it derive: the draft's own `topic:` tags plus every category carried
by at least two papers and at least 20% of the papers it cites. Sections get their own coverage
for the suggest column:

```python
create {"path": "draft/edit", "id": "<slug>", "meta": {"covers": ["noxrr", "nh3-synthesis"]}}
create {"path": "draft/edit", "id": "dc<heading>", "covers": ["noxrr"]}  # per-section
```

An empty list clears either declaration and returns to derived coverage.

## Dismiss a candidate — cite_gap_dismiss

A considered-and-rejected paper gets an `off-topic-for` verdict so it
stops reappearing — in cite-gap and in the integration pending view:

```python
create {"path": "draft/put", "id": "<slug>", "cite_gap_dismiss": "pa<N>", "reason": "…"}
```

## The cite_gap worker note

Each processed `classify_topics` batch refreshes pending counts for
public drafts using the public corpus. It writes a one-line note into
`meta.cite_gap` when new candidates appear — the outline shows it on the
draft's next open. No events, no push: the draft pulls the audit when it
asks.
