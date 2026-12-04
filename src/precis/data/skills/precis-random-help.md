---
id: precis-random-help
family: tools
title: precis — random corpus pick
summary: corpus serendipity — random block pick for discovery, warm-up, sanity checks
answers:
  - how do I stumble into something in the corpus I didn't know to search for?
  - how do I sanity-check that a fresh corpus actually has content?
  - how do I mint a random short opaque identifier?
applies-to: random/get
kinds: [random]
tags: orientation
status: active
---

# precis-random-help — stumble into something you didn't know to ask for

`random` is a discovery kind. One call, one pick: a canonical handle
into the corpus plus a drill-down hint. Useful for warm-up,
inspiration, sanity-checking a fresh corpus.

## Stumble into a random block of the corpus
## Pick something I didn't know to ask for
## Warm up by sampling whatever's in here

```python
get {"path": "random/get"}
```

Returns the handle of one undeleted embedded block, a short preview,
and a `get {"path": "paper/get", "id": "<handle>"}` call that fetches the block in full. Repeat the call
to keep spinning.

```text
# random
`pc5`

Food security depends on resilient supply chains that …

Next:
  get {"path": "paper/get", "id": "pc5"}              — read this block
  get {"path": "random/get"}         — another random pick
```

The handle is copy-pasteable into any `link=` target or `id=`. For a
slug kind with a chunk code the pick is that chunk handle (paper →
`pc<id>`); numeric kinds return their record handle (`me<id>`,
`td<id>`, …) and oracle returns its tradition handle (`or<id>`).

## Sanity-check a fresh corpus

If `get {"path": "random/get"}` raises `NotFound: corpus has no embedded
blocks`, ingest hasn't run yet — ask the user to run the embed worker,
or wait for the background job to land. A successful pick means the
store is alive and at least one block has an embedding.

## Mint a random short identifier
## Get a unique opaque handle for a tag or correlation id

```python
get {"path": "random/slug"}  # 4-char default
get {"path": "random/slug", "len": 8}  # longer
get {"path": "random/slug", "alphabet": "alnum"}  # a-z + 0-9
```

Returns a fresh short string — no markdown wrapper. Use it as a tag
value (`session:k7m3`), a correlation id, or any opaque handle where
uniqueness matters more than meaning. Don't use it as a human-readable
slug (encode meaning instead) or as a cryptographic key (too short).

Length clamps to `[1, 64]`. Alphabets: `crockford` (default, 32 chars,
no 0/o/1/l), `lower` (a-z), `alnum` (a-z + 0-9), or a literal string
of ≥ 2 distinct characters.

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-paper-help]] — where most picks land
- [[precis-oracle-help]] — tradition-scoped pick
