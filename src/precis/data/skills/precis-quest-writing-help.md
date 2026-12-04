---
id: precis-quest-writing-help
family: work
title: precis — writing a quest that stays a quest
summary: judgment for authoring a striving — vision vs BHAG vs SMART, choosing the tick body (materials/weave/inquiry), one-sentence + plain-language + no-jargon checklist, why technique/paper content belongs in the graph not the statement, and why quests must stay few
answers:
  - how do I tell a vision apart from a BHAG or a SMART goal when writing a quest?
  - which quest_body should I set — materials, weave, or inquiry?
  - what's the one-sentence test for a well-written quest?
  - where does the technical detail go if not in the quest itself?
  - why should quests stay few in number?
applies-to: quest/put — the judgment call before you call it
tags: drafting, workflow
kinds: quest
status: active
---

# precis-quest-writing-help — writing a quest that stays a quest

This is the **judgment** companion to [[precis-quest-help]] (the verb
reference — quest/put, quest/tag, quest/link, quest/get, logbook, the direction tree). That doc
tells you *how* to call the API once you've decided what to write; this
one is about **what makes a good striving statement**, and where the
technical detail that inevitably wants to attach to it should actually
live.

Wordsmithing the statement against the checklists below doesn't require
delete + recreate — `create {"path": "quest/edit", "id": "<N>", "mode": "replace", "text": "…"}` rewrites the founding text in place, keeping the id, the
logbook, and every `serves`/`served-by` link intact (`create {"path": "quest/put", "id": "<N>", "text": "…"}` is a different call: it
only ever *appends* a logbook entry).

## The ladder: vision → BHAG → SMART goal

Borrowed from strategy literature (Collins' BHAG, Google's OKRs), three
distinct tiers of ambition map cleanly onto this system's own layers:

| tier | horizon | achieved when | this system's kind |
|---|---|---|---|
| **vision** | 5–10+ yr, open-ended | never fully — it's the asymptote | **quest** |
| **BHAG** | 10–30 yr, concrete finish line, ~70% success bar | a measurable stretch is hit | a **big project** that `serves` the quest |
| **SMART goal** | one cycle, scoped | fully, ~100% expected | an ordinary **todo** |

A quest belongs at the **vision** tier only. Confusing it with a BHAG
(give it a finish line) or a SMART goal (give it a technique name and a
benchmark number) is the single most common way a quest goes wrong —
it stops orienting and starts describing one experiment.

## Choosing a body: does this striving search a materials space?

The autonomous tick (the coordinator loop [[precis-quest-help]] describes)
has three bodies, selected by `meta.quest_body` at mint time (or patched
in later, `create {"path": "quest/edit", "id": "<N>", "meta": {"quest_body": "..."}}`):

- **materials** (the default — leave `quest_body` unset) — a catalyst/
  materials-discovery search: propose a candidate `structure`, simulate
  it, rank the Pareto frontier, repeat. Pick this whenever the striving's
  progress is measured by *converging on a design* — "a palladium
  catalyst that ammonia-oxidises below 0.5 eV", not "understand ammonia
  oxidation mechanisms".
- **`"weave"`** — a paper-writing/topic-dossier quest: integrate served
  papers into a living review draft. Pick this for a striving whose deed
  is a written synthesis, not a discovered material.
- **`"inquiry"`** — reads, reasons, and synthesises; no proposals, no
  Pareto frontier. Pick this for a striving that has **no candidate
  materials to search over at all** — a literature-synthesis quest, a
  landscape survey, an open standing question the tick should keep
  chewing on via lit-search and synthesis rather than design
  proposals it has nothing to build.
- **`"roadmap"`** — grows a **pathway** (one bet) / **capability**
  (measurable axis spine) / **rung** (completable step, cited on
  completion) graph from measured top-down/bottom-up gaps, instead of
  proposing materials or writing prose. Pick this for a striving that is
  itself a chain of steps toward a target, where each step needs to cite
  a real number before it counts. Mint the root with this body; mint
  capability and pathway quests the same way and link them `serves` the
  root — they hold data (`rubric_objectives`, `demand`, `supply`) but
  never tick themselves. Rung mechanics, the rung meta contract, and the
  three roles: [[precis-roadmap-help]].

Get this wrong in the unmarked direction and the tick still runs, just
uselessly: a `materials`-body tick asked to search a space that doesn't
exist (no chemistry to propose) can never produce anything it recognises
as progress — it narrates instead, forever. Get it wrong the other way
(marking a genuine materials search as `inquiry`) and it can propose but
never will, because the body was told not to. When in doubt, default:
leave `quest_body` unset unless the striving is unmistakably
literature-only or paper-writing — an accidental `materials` body on a
non-materials quest degrades to "reasons but proposes nothing" (mildly
wasteful prompt real estate); an accidental `inquiry` on a real materials
search silently caps its deed count at zero.

## The one-sentence test

Write the striving as **one sentence, roughly 15–30 words, plain
language** — the existing quests in this system hold the line:

- *"A world that runs light on the planet — energy, materials, and
  manufacturing that heal rather than harm."*
- *"Structures lighter than air — very fine, sturdy-or-precise — that
  float high in the atmosphere."*

Run every draft striving through these checks before minting:

1. **Could a stranger repeat it back after one read?** If it needs a
   footnote, it's not a vision yet.
2. **No acronyms, no benchmark names, no method names.** "DeepSciVerify",
   "Micro-F1", "ROLE3:own" — none of these belong in a striving
   statement. If a sentence needs one to make sense, that sentence is a
   **finding or logbook entry**, not the quest (see below).
3. **Specific enough to exclude something.** "Make precis better" fails
   (it could describe any pursuit unchanged); "don't let precis get
   bamboozled by a bad paper" passes (it names a specific failure mode
   it's against).
4. **Names a future state, not an activity.** "Verify claims" is a task;
   "don't let precis get bamboozled by a bad paper" is a state of the
   world.
5. **No superlatives or empty adjectives** — "best-in-class",
   "world-class", "cutting-edge" signal you're filling space, not
   describing a destination.

The rubric that follows the blank line is **axes, not a paragraph**:
3–5 short noun phrases joined by `·` (`NH₃ selectivity · yield ·
stability`), never a sentence with citations or a specific paper's
metric in it.

## Where the technical detail goes: the graph, not the quest

A quest and its literature are different documents for a reason. The
**striving + rubric is the compass** — it should read the same in five
years. The living synthesis is the **graph** — findings, papers and
direction todos linked `serves` ([[precis-quest-help]]) — and this is
where a specific technique, a specific paper, a specific benchmark
number belongs, cited properly once the paper is in the corpus
([[precis-cite-paper-help]]):

- Quest: *"Don't let precis get bamboozled by a bad paper."*
- Finding `serves` the quest: *"Selective evidence escalation — verify
  a claim against the cited paper's abstract first, escalate to
  full-text only when the abstract-level verdict is uncertain
  [pc1234]. Reports 86.7 Micro-F1 on SCitance... Caveat: assumes the
  abstract itself is a faithful summary — an inflated or vague abstract
  lets a bad claim through unchecked."*

If the paper isn't ingested yet, the technique is a **hypothesis
finding** (`hypothesis=True`, `serves` the quest — unproven, worth
testing) rather than folded into the
founding text — or better, hold off until it's actually stubbed and
grounded, so the finding can cite it for real instead of describing it
from memory.

## Quests must stay few

Aspirational-OKR practice caps the count deliberately — roughly one big
aspirational objective per grand pursuit, the rest committed — and the
same discipline applies here. Before minting a new quest, ask: does
this **serve** an existing grand quest instead of standing alone?

```python
create {"path": "quest/link", "id": "<new>", "target": "quest:<grand>", "rel": "serves"}
```

A proliferation of unlinked top-level quests is a sign something should
have been a project, not a new vision.

## Worked example — a quest gone wrong, and its fix

A first draft for a literature-integrity quest read:

> *Keep scientific-literature integrity practices at the frontier —
> claim-to-citation alignment, reproducibility, and citation grounding
> — across everything precis reads, cites, and reports.
> Rubric: claim–citation alignment rate · hallucinated/unsupported-citation
> rate down · evidence-retrieval efficiency (resolved without full-text
> where possible) · coverage of adopted techniques across the ingested
> corpus*

Workable, but already leaning technical — and a second draft folded a
specific paper's abstract, Micro-F1 score, and benchmark name directly
into the striving text. Neither belongs at this tier. The corrected
quest:

> *Don't let precis get bamboozled by a bad paper — keep every
> practical pursuit grounded in evidence that actually holds up.
> Rubric: claims traced to real evidence · false leads caught early ·
> checking effort spent where it counts, not wasted chasing certainty*

— one sentence, no jargon, and it `serves` the existing grand quest
("a world that runs light on the planet") instead of standing alone,
because a bogus paper wastes real time on the practical work already
running there. The paper and its benchmark moved to a finding
`serves`-linked to the quest, to be cited once actually ingested — not
described from memory.

## See also

- [[precis-quest-help]] — verbs, lifecycle, logbook, the direction tree
- [[precis-roadmap-help]] — the roadmap body's rung contract and roles
- [[precis-cite-paper-help]] — citing a paper properly in the graph
- [[precis-perplexity-help]] — research a technique before writing it up
