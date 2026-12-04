---
id: precis-oracle-help
family: tools
title: precis — consult an oracle for a perspective shift
summary: wisdom-tradition consultation — stoic, zen, iching collections; random or numbered entries
answers:
  - what wisdom traditions are available to consult?
  - how do I pull a random Stoic / Zen / I-Ching passage?
  - how do I consult an oracle through a persona, like a scientist or a leader?
  - how do I cite an oracle entry with provenance in my writing?
  - how do I look up a specific oracle entry, like I-Ching hexagram 49?
applies-to: oracle/get, search t="oracle", oracle/tag, oracle/link
status: active
tags: [orientation, addressing]
kinds: [oracle]
---

# precis-oracle-help — consult an oracle

Oracles are curated wisdom-tradition collections in the store
(`stoic`, `zen`, `iching`, …). The canonical address is the tradition's
**record handle** `or<id>` (e.g. `or7`) — list the traditions to read it
off, then paste it back. Each tradition holds numbered entries you pull
with `or<id>~N` (or at random).

## List the available oracle traditions
## See what oracles I can consult
## What wisdom traditions are loaded?

```python
get {"path": "oracle/get"}  # list all traditions live in this build
```

The list is build-specific — call it to see what's available. Each row
leads with the tradition's `or<id>` handle; copy it for the calls below.

## Consult an oracle for a random principle
## Pull one entry from a tradition
## Get a random Stoic / Zen / I-Ching passage

```python
get {"path": "oracle/get", "id": "or7"}  # one random entry, by handle
get {"path": "oracle/get", "id": "zen"}
get {"path": "oracle/get", "id": "iching"}
```

Calling a tradition with no selector returns one entry chosen
at random (~150 tokens). Use this to perturb a stuck deliberation:
read the entry, notice your reaction, treat the reaction as the
signal.

**Why the randomness — p-hacking, made honest.** The oracle runs the
mechanic that's *fraud* in statistics: roll a random provocation, keep
the one that lights up. It's honest here because the roll is only the
**prompt**, never the finding — the entry is a nudge to react to, not a
conclusion, and anything it sparks still has to be verified downstream.
Same move, made legitimate by putting the check *after* the roll.

## Consult a persona — think as a scientist, leader, or artist

```python
get {"path": "oracle/get", "id": "scientists"}  # a random scientist's stance
get {"path": "oracle/get", "id": "leadership"}  # a commander/statesman stance
get {"path": "oracle/get", "id": "artists"}  # an artist/composer stance
```

The `scientists` / `leadership` / `artists` traditions are *stances* to
inhabit for one pass (Feynman, Napoleon, Miles Davis, …), not aphorisms.
Adopt the entry as a lens: let it colour how you sample, read, and
connect — the same steps in a different register.

## Consult with a lens — bias the draw across traditions

```python
get {"path": "oracle/get", "lens": ["sci"]}  # 50% scientists, 50% the rest
get {"path": "oracle/get", "lens": ["sci", "art"]}  # union the favoured sets
```

A **lens** biases *which* tradition the random draw favours without
silencing the others: `sci` draws 50% from `scientists` and 50% evenly
across every other loaded tradition (even across *traditions*, so a
64-entry tradition doesn't drown out a 6-entry one). Predefined lenses:
`sci` (scientists), `lead` (leadership), `art` (artists), `people` (all
three). The dream cycle uses `sci` for its per-pass stance.

## See every entry in a tradition
## Browse a tradition's full catalogue
## What entries does the I-Ching contain?

```python
get {"path": "oracle/get", "id": "or7", "view": "index"}  # titled catalogue, by handle
get {"path": "oracle/get", "id": "or7/index"}  # path form
```

Rows are drillable: paste the entry selector (`or7~N`) as `id=`.

## Fetch a specific oracle entry
## Read entry N of a tradition deterministically
## Get I-Ching hexagram 49

```python
get {"path": "oracle/get", "id": "or7~4"}  # entry 4 of stoic (or7), by handle
get {"path": "oracle/get", "id": "iching~49"}  # Hexagram 49
```

Positions are 1-indexed; I-Ching numbers match the standard hexagram
sequence. The response trailer carries prev/next/index hops.

## Search across or within traditions
## Find an oracle entry matching a theme
## Which passage talks about impermanence?

```python
search {"t": "oracle", "q": "impermanence"}  # all traditions
search {"t": "oracle", "q": "timely change", "scope": "iching"}  # within one
```

Searches entry **bodies**, not just tradition titles — a query for
`impermanence` matches the hexagram / passage text itself (mechanics +
degrade behavior: `precis-search-help`). Each result leads with the
entry handle `or<id>~N` (the deterministic address); order is the
relevance signal. To fetch the entry, call `get {"path": "oracle/get", "id": "or<id>~N"}`.

## Cite an oracle entry in writing
## Quote a passage with provenance
## Record that this principle informed a decision

```python
get {"path": "oracle/get", "id": "or7~9"}  # fetch the entry text, by handle
create {"path": "citation/put", "text": "The impediment to action advances action.", "source_handle": "or7~9", "source_quote": "The impediment to action advances action.", "link": "me88", "rel": "supports"}
```

Cite by the entry handle `or<id>~N`. The entry title and tradition name
come back in the response header.

## Link or tag an oracle entry
## Annotate an oracle with a topic or relationship
## Mark this passage as the one that decided X

```python
create {"path": "oracle/tag", "id": "or7", "add": ["topic:decision-aid"]}
create {"path": "oracle/link", "id": "or7", "target": "me88", "rel": "supports"}
```

Open tags (`topic:*`, `project:*`) work freely. Tradition bodies are
curated; `oracle/put` is not exposed.

## When to reach for an oracle

- Analysis paralysis — two options balance; pull one entry, watch
  for the flinch.
- Stuck loop — same reasoning running in circles; a random reframe
  unsticks it.
- Pre-commit check — pull before shipping; if the principle
  contradicts the choice, take that seriously.
- Session warm-up — cheap starting angle when the agent has no
  context yet.

The oracle perturbs; the decision is still yours.

## See also

- [[precis-random-help]] — random pick from the whole corpus
- [[precis-citation-help]] — quote oracle entries with provenance
- [[precis-memory-help]] — log the decision an oracle helped make
- [[precis-overview]] — verbs and kinds
