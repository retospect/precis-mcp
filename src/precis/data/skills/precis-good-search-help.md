---
id: precis-good-search-help
family: paper
title: precis — run a deep paper search campaign
summary: good_search for multi-step research — submit, tune triage, read fused results, and verify sources before citing
answers:
  - when should I use good_search instead of plain paper search?
  - how do I start a good_search campaign and read its results?
  - what do want, budget_usd, pool size, batch size and fan-out control?
  - does good_search create a parent todo or write citations?
applies-to: search (kind='paper'), put/get (kind='job', job_type='good_search')
status: active
tags: [workflow]
kinds: [paper, job]
---

# precis-good-search-help — deep paper search

Use `good_search` for a multi-step research question where several
phrasings and a large candidate set warrant relevance triage before
you read. For a known DOI, exact title, or quick topic lookup, use
plain paper search. For multiple phrasings with immediate hits you
can triage yourself, use the inline broad search in [[precis-search-help]].

## Start and poll a campaign

```python
search(kind="paper", q="How has urban tree canopy affected nighttime heat?",
       queries=["nighttime cooling from urban trees", "canopy and nocturnal heat island"],
       args={"good": True})
# deep search queued: job=8123 status=queued
get(kind="job", id=8123)
```

Supply the main question in `q`. Optional `queries` are alternate
phrasings and `answers` are sample sentences an answering passage might
contain. The coordinator uses up to eight of each as additional
lexical search legs, fuses their ranks, then sends batches of candidates
to model-based relevance triage. Supply your own alternate phrasings
when recall matters.

The call returns a job handle immediately. Read its status on a later
tick or after other work. Identical in-flight submissions on this
route reuse the campaign, and the submit route admits up to three
concurrent campaigns by default.

## Choose a parent todo and tune triage

The search route creates an ephemeral parent todo for a new campaign.
Its auto-check closes it on campaign success. Failure leaves the todo
open with a child-failure signal. The triage jobs are children of the
coordinator. To attach a campaign to an existing todo, submit a job
directly with the live todo's numeric ID:

```python
put(kind="job", args={
    "parent_id": 123,
    "job_type": "good_search",
    "executor": "coordinator",
    "params": {"q": "How has urban tree canopy affected nighttime heat?",
               "want": "papers", "max_children": 2},
})
```

- `want` defaults to `chunks`. `papers` also returns a deduplicated paper
  list in ranked encounter order. `citations` currently returns the
  same kind of shortlist as `chunks`.
- `budget_usd` (direct-job params only) paces the campaign: the
  coordinator releases one triage batch at a time and releases the
  next only while billed spend stays under the budget — a soft cap,
  since cost lands on return and an in-flight batch can overshoot.
  Batches never released drop out: `partial: true`, a
  "budget reached" note, and the ledger total in `spend_usd`.
- The worker defaults are a pool of **100 candidates**, **30 per
  triage batch**, and **at most 4 triage children**. Operators can
  configure these with `PRECIS_GOOD_SEARCH_POOL`,
  `PRECIS_GOOD_SEARCH_TRIAGE_BATCH`, and `PRECIS_GOOD_SEARCH_MAX_CHILDREN`.
  Direct-job params can override the fan-out ceiling with
  `max_children`. If batch capacity is smaller than the pool, the
  lowest fusion ranks are left unjudged and still count as considered.

## Read the shortlist and cite evidence

The coordinator's job summary shows up to 50 kept hits. Read the
structured result with
`get(kind='job', id=8123, view='raw', args={'meta_key': 'result'})`.
Each entry in `meta.result.chunks` carries a chunk handle, paper,
relevance, rationale (`why`), and optional `best_quote`. Ranking
combines model relevance with the fused retrieval rank. Check
`considered`, `kept`, `children_failed`, `partial`, and `timed_out`
before treating the shortlist as coverage. A successful campaign can
still be partial.

Open the returned handle with `get(kind='paper', id='<handle>')`.
Treat the rationale and suggested quote as leads. Verify the wording
and claim against the source passage before citing it. The campaign
writes no citation records, including with `want='citations'`. Use
[[precis-citation-help]] to ground and record citations when needed.
