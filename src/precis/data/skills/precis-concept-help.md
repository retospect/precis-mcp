---
id: precis-concept-help
family: memory
title: precis — concept kind (personal knowledge-graph nodes)
summary: capture, read and link a concept — one node per term in the learner's knowledge graph: a canonical name, a definition, aliases, a mastery field the anki cards feed, and typed edges (has-prerequisite / analogy-of / contrasts-with); most nodes are promoted from paper glossaries
answers:
  - how do I create or capture a concept (concept/put) with a name and definition?
  - what does concept/get show — name, definition, aliases, mastery, state?
  - how do I link two concepts (prerequisite, analogy, contrast)?
  - where do concepts come from, and what is meta.cohorts?
  - how do I rename or reword a concept?
  - how does a concept's mastery or state change?
applies-to: get/search/put/delete/tag/link (kind='concept')
status: active
tags: [workflow]
kinds: [concept]
---

# precis-concept-help — the `concept` kind

A `concept` (`cn<id>`) is one node in the learner's personal knowledge
graph — a term or idea with a canonical name, a one-line definition and a
continuous `mastery` field the study loop maintains. Objectives are
concepts: link them `serves` to a quest ([[precis-quest-help]]). The
shared, agreed-on term taxonomy is the `taxon` kind
([[precis-taxon-help]]) — a taxon is a term the corpus curates, a concept
is a term *you* are learning.

## Capture a concept

```python
create {"path": "concept/put", "text": "overpotential — the extra voltage beyond equilibrium a reaction needs"}
create {"path": "concept/put", "text": "activity — the thermodynamic effective concentration", "dry_run": true}
```

`text` is `<name> — <definition>`: an em-dash, a whitespace-surrounded
en-dash or a newline splits the two (an unspaced `Lennard–Jones` en-dash
stays in the name); a colon does not split. The name is canonical — `meta.name`, with a
lowercased whitespace-collapsed `meta.norm_name` as the dedup anchor —
and the definition is the searchable card: name + definition + aliases
embed as one text, so retrieval is definition-anchored, not
name-anchored. `dry_run` writes nothing and lists the nearest live
concepts to that card — read it before minting a near-duplicate.

A term the human keeps asking about can also arrive tagged
`twin:asked` — the card-forge pass mints asked concepts first
([[precis-anki-help]]). The daily `walk_cards` pass queues the same way
for existing concepts a login focused or met one hop out on `/eye`
(`source="walk"`): it never mints a concept, and skips mastered or
already-carded ones.

## Read and search

```python
get {"path": "concept/get", "id": "cn12"}
search {"t": "concept", "q": "the extra voltage a reaction needs"}
get {"path": "concept/get", "id": "cn12", "view": "fisheye", "depth": 1}
```

`get` renders name, definition, `aka:` aliases, `mastery` (0–1) and the
derived `state`. `search` matches the card text. The fisheye ladder
renders the typed edges as a `Concepts:` ring ([[precis-fisheye-help]]).

## meta keys a concept carries

| key | value |
|---|---|
| `name`, `norm_name` | the canonical name and its normalized dedup anchor |
| `definition` | the one-line gloss the card embeds |
| `aliases` | alternate names folded into the card text (`aka:` on get); present on richer promoted nodes |
| `mastery`, `mastery_updated_at` | the 0–1 field and its stamp — written by the mastery pass, never by `concept/put` |
| `state` | derived: `candidate` → `active` → `mastered` (mastery ≥ 0.7) |
| `cohorts` | the reading cohorts the node serves — a list; one node serves several |
| `source_glossary_version` | provenance stamp on a glossary-promoted node |
| `asked_count` | how often the human asked "what is X?" for this term |

## Link concepts — the typed edges

```python
create {"path": "concept/link", "id": "cn9", "target": "cn4", "rel": "has-prerequisite"}  # learn cn4 before cn9
create {"path": "concept/link", "id": "cn9", "target": "cn7", "rel": "contrasts-with"}    # a confusable pair
create {"path": "concept/link", "id": "cn9", "target": "cn8", "rel": "analogy-of"}        # structurally analogous
create {"path": "concept/link", "id": "cn9", "target": "quest:7", "rel": "serves"}        # an objective
create {"path": "anki/put", "text": "…{{c1::…}}…", "link": "cn9", "rel": "represented-by"}  # card renders cn9
```

`has-prerequisite` is the learning DAG (`prerequisite-of` reads the
same edge from the other end); `analogy-of` and `contrasts-with` are
symmetric. `represents` / `represented-by` binds the concept to the
anki cards that render it — the stored edge is always
`concept —represents→ card` (the card forge's direction), so from the
card side spell it `represented-by`; a `represents` out of a card
refuses. The mastery pass folds those cards' review stats back into
`mastery`. `derived-from` points at the paper a promoted node was
extracted from.

## Where concepts come from — glossary promotion

Most nodes arrive through the reading-prep promotion pass, not by hand:
a paper's glossary terms become concepts, deduped corpus-wide on
`norm_name` — one node per term, not one per paper. A name the corpus
already holds gains the new paper as a `derived-from` edge and joins
`meta.cohorts`; its definition and mastery stay untouched. Two senses
of one name therefore share a node today — disambiguate in the name
itself (`overpotential (electrode)` vs `overpotential (cell)`) when the
senses must stay separate.

## Change a concept — there is no edit door

Bodies are immutable and `meta.mastery` moves only through the mastery
pass. To reword a definition or fix a name, `concept/delete` the node and
re-`concept/put` it; carry the old name inside the new definition or aliases if
the old spelling should keep resolving — a rename preserves nothing on
its own. Retire a wrong node with `destroy {"path": "concept/delete", "id": "cn…"}`.

`concept/delete` cascades to cards (gr742735): a live precis-authored `anki`
card bound to the node by `represents`/`represented-by` retires with it,
and the next `anki_sync` removes its notes from the mirror — one
exception: a card that *also* represents another still-live concept
keeps that home and stays live. That includes the delete-and-recreate
reword path — the re-`concept/put` node is a new `cn<id>` and the old cards do
not follow, so recreate means re-authoring or re-linking cards, not just
re-minting the concept. Concept-less cards that survive (never linked,
or orphans from before the cascade) list under *No live concept* on
`/learning`. A `represents` link onto a retired concept is refused —
re-point the card at a live `cn<id>` instead — and so is one onto a
retired card: re-homing cannot un-retire it, so `anki/put` a fresh card.

## See also

- [[precis-anki-help]] — the card forge: `represents` links, mastery refresh, leech rework
- [[precis-quest-help]] — a concept as an objective (`serves`)
- [[precis-taxon-help]] — the shared term taxonomy (the other term kind)
- [[precis-fisheye-help]] — the `Concepts:` link ring
- [[precis-search-help]] — search modes and `under=`
