---
id: precis-math-help
family: tools
title: precis — facts and world data via Wolfram Alpha
summary: computational knowledge via Wolfram Alpha — facts, world data, unit conversion, math expressions
answers:
  - how do I look up a fact or world-data value, like a population or a physical constant?
  - when do I use math (Wolfram) instead of calc?
  - how do I force a fresh Wolfram call instead of the cached answer?
  - what env var does the math kind need?
applies-to: math/get
tags: [external-sources, troubleshooting]
kinds: [math]
status: active
---

# precis-math-help — facts and world data via Wolfram Alpha

`math` answers a natural-language `q=` with text from Wolfram Alpha.
Paid (~$0.002/call); cached automatically so repeats are free.

## Ask Wolfram a question
## Look up a fact or world-data value
## I need a number Wolfram would know

```python
get {"path": "math/get", "q": "population of Ireland"}
get {"path": "math/get", "q": "speed of light in km/h"}
get {"path": "math/get", "q": "orbital period of Jupiter"}
get {"path": "math/get", "q": "10000 BTC in USD"}
get {"path": "math/get", "q": "integrate sin(x)*cos(x) dx"}
get {"path": "math/get", "q": "eigenvalues of [[2,1],[1,3]]"}
```

`id=` and `q=` are equivalent. Queries are canonicalised (lowercase
+ whitespace collapse) so casing variants share one cache row.

`get {"path": "math/get", "q": "<q>"}` computes a fresh answer via Wolfram (then
caches). `search {"t": "math", "q": "<q>"}` does **not** call Wolfram — it
only searches prior cached results by semantic similarity, so a query
never asked before returns nothing. Use `math/get` to compute.

`get {"path": "math/get", "id": "/recent"}` lists the most recently cached
queries, newest first — same cache-backed shape as `perplexity-*`.
A **failed** Wolfram call (timeout, no-parse, empty result) is stored
as a stale row holding the failure text, so it shows in `/recent` and
in `search` beside real answers until the same query succeeds: a hit
there isn't evidence the query resolved; read the row.

## When to use math vs calc

| Use `math` for | Use `calc` for |
|---|---|
| World data (populations, GDP, distances) | Arithmetic, algebra on values you have |
| Physical constants, unit conversions | Symbolic SymPy work, no network |
| Anything wolframalpha.com handles | Anything SymPy handles |
| Paid (~$0.002/call, cached) | Free, local |

```python
get {"path": "calc/eval", "q": "42 * 365"}  # local SymPy, free
get {"path": "math/get", "q": "speed of light in km/h"}  # Wolfram, paid
```

If the answer doesn't need world data, prefer `calc`.

## Re-fetch a math result
## Force a fresh Wolfram call
## How do I bypass the cache for one query?

Math results are pinned (deterministic for a fixed query), so
`math/get` never re-fetches on its own. To force a fresh call:

```python
get {"path": "math/get", "q": "<query>", "refresh": true}
```

The stored row is overwritten in place; there is no `math/delete`.

## When math fails

- Timeout (~20s upstream): rephrase more specifically.
- Wolfram doesn't parse the query: response includes `Did you mean: …`.
- Empty result: response says so explicitly.

A failed query is not kept, so asking again, same or rephrased, makes a
fresh Wolfram call.

Every response carries Wolfram's attribution footer with a verify
link and a paste-ready citation.

## List recent math lookups

```python
get {"path": "math/get", "id": "/recent"}
```

The generic cache-backed listing (`CacheBackedHandler`, shared with
`web`/`youtube`) — most recent cached queries first.

## Required env

`WOLFRAM_APP_ID` must be set. Free App ID:
<https://products.wolframalpha.com/api>.

## See also

- [[precis-overview]] — verbs and kinds
- [[precis-cache]] — TTLs, pinning, force-refresh
- [[precis-perplexity-help]] — websearch / perplexity-reasoning / perplexity-research
