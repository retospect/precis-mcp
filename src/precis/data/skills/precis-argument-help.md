---
id: precis-argument-help
family: drafting
title: precis — build a defensible argument as a reusable lemma/inference graph
summary: the reasoning shadow beside a draft — state lemmas, chain inferences, keep it out of the published prose
answers:
  - how do I state a lemma or chain an inference without it leaking into the published draft?
  - what's the operator vocabulary for meta.rule in an argument chain?
  - what happens to downstream conclusions if I retract a lemma?
  - when should I NOT use the argument graph?
applies-to: memory/put, memory/get, memory/link, memory/tag, finding/put, finding/get, finding/link, finding/tag
status: active
tags: [drafting, workflow]
kinds: [memory, finding, draft]
---

# precis-argument-help — the reasoning shadow beside a draft

While writing, you cite sources and draw conclusions from them. The
argument graph externalises *that reasoning* as small, individually
defensible steps — so it survives the turn, is reusable across drafts
and personas. Review those steps when a source changes or is retracted.

## What the argument graph is (and is not)

A shadow layer of small, reusable steps beside a draft: **lemmas**
(claims) and **inferences** (reasoning steps that combine lemmas into a
new one). It is:

- **NOT published.** Lemmas and inferences never `\cite{}` — same rule
  as `finding`. The draft's reader-facing citation is always the
  primary source (`[pc893]`); the argument graph is the writer's-aide
  layer behind it.
- **NOT a proof checker.** precis does not verify that a conclusion
  follows from its premises — you *assert* the logical step
  (`meta.rule`), and precis stores the records and typed edges. Verify
  each premise, inference and caveat before relying on the conclusion.
- **Sparse and opt-in.** A grounded lemma comes free from a `finding`
  you already made. Mint an inference node only at a genuinely
  contestable reasoning step — not one per sentence. If you're minting
  a lemma for every clause, that's a smell (mirrors the `finding`
  spin-breaker discipline — see "When NOT to use it" below).

## State a lemma

Two kinds of lemma, one routing test: **does it pin to a single corpus
source?**

- **Yes → it's a `finding`, not a `kind:lemma` memory.**
  `create {"path": "finding/put"}` already refuses a sourceless claim ("If this is
  your own synthesis with no single source, it is NOT a finding —
  record a memory instead"); the same test routes the other way — a
  claim with one clean source belongs in `finding`, not here. See
  `precis-finding-help`.
- **No (derived / composite / sourceless judgment) → `memory` tagged
  `kind:lemma`.**

```python
create {"path": "memory/put", "text": "The cited memory records a three-electron pathway.", "tags": ["kind:lemma"], "link": "me893", "rel": "cites"}

create {"path": "memory/put", "text": "The cited memory records the intermediate under N2 ambient.", "tags": ["kind:lemma"], "link": "me999", "rel": "cites"}
```

`rel='cites'` records the readable source record this lemma rests on.
Read that source and its evidence before relying on the lemma. State the
scope and any caveats in prose so the inference can be checked later.

## Chain an inference

Create the `kind:inference` node, attach each premise with
`derived-from` (the inference *was produced from* its premises — reused,
not a new relation), set `meta.rule` + `meta.warrant`, then `entails`
the conclusion:

```python
# 1. the inference node — rule + warrant go straight on memory/put
infer = create {"path": "memory/put", "text": "From X (pc893) and Y (pc999), the shared intermediate implies a common three-electron mechanism.", "tags": ["kind:inference"], "rule": "and-intro", "warrant": "both lemmas hold under the same ambient (N2), so the shared-intermediate claim composes cleanly"}
# → memory id=501

# 2. attach the premises (each lemma "derived-into" the inference)
create {"path": "memory/link", "id": 501, "target": "me<lemma-A-id>", "rel": "derived-from"}
create {"path": "memory/link", "id": 501, "target": "me<lemma-B-id>", "rel": "derived-from"}

# 3. the conclusion — a fresh, reusable lemma
concl = create {"path": "memory/put", "text": "The reaction proceeds via a common three-electron mechanism under N2 ambient.", "tags": ["kind:lemma"]}
# → memory id=502
create {"path": "memory/link", "id": 501, "target": "me502", "rel": "entails"}
```

Read it back as: *"L_A `derived-into` I, L_B `derived-into` I, I `entails`
Z"* — "from A and B, infer Z." No single premise alone claims to entail
Z; the inference node carries the joint step. `meta.rule` and
`meta.warrant` can also be set later via
`create {"path": "memory/edit", "id": 501, "rule": "<rule>", "warrant": "<warrant>"}` — no body rewrite
required.

## The operator vocabulary (`meta.rule`)

Free text — precis doesn't validate it — but these are the scannable
defaults, so prefer one when it fits:

| `rule` | Reads as |
|---|---|
| `modus-ponens` | If P then Q; P holds; therefore Q. |
| `and-intro` | P holds, Q holds; therefore P ∧ Q. |
| `or-elim` | Either P or Q leads to R; therefore R. |
| `abduction` | R is observed; P would best explain R; therefore (tentatively) P. |
| `statistical` | The pattern holds across N cases; therefore it generalises (with the usual caveats). |
| `analogy` | P holds in a structurally similar system; therefore (tentatively) P holds here. |
| `generalisation` | P holds in every case examined; therefore P holds in general. |

## Read the argument

```python
get {"path": "memory/get", "id": 501, "view": "fisheye", "depth": 2}
get {"path": "memory/get", "id": 501, "view": "links"}
```

Read the focus and its neighbours, then follow each premise's handle.
Link notes explain how a premise contributes to the conclusion.

## Recursion

A conclusion lemma is just another `kind:lemma` memory — it can serve as
a premise for the next inference. This is how the graph deepens without any new machinery:
mint I2 with `derived-from` → the earlier conclusion (plus any other new
premises), `entails` → a new lemma, and so on. Inspect a bounded neighbourhood with `view='fisheye'`, then read
premise handles individually to continue the review.

## The publication boundary

Keep the inference's handle and scope in the writer's research notes.
Published citations should name the primary source through a grounded
finding hub; a memory inference is a reasoning aid. See
[[precis-draft-cite-help]] for the draft's citation grammar.

## When NOT to use it

- **First-time claims, opinions, rhetoric.** Those are prose — write
  them into the draft directly. A lemma is for a claim you'll *reuse* or
  whose *provenance/validity* matters enough to track.
- **A single-source empirical claim.** That's a grounded `finding` (see above).
- **Over-producing lemmas.** One inference node per genuinely
  contestable step, not per sentence — mirrors the `finding` spin-breaker
  guidance (`precis-finding-help`). If the argument graph for a short
  draft has dozens of nodes, you're probably mining connective tissue
  that belongs in prose.

## Review premises when their evidence changes

Read the inference's `derived-from` links and verify every premise against
its current evidence. If a source is retracted or its scope changes, review
the downstream conclusions explicitly and correct or retire unsupported
claims. Preserve the investigation on the owning research task.

## State where a claim breaks

A caveat is the *negative/limiting* complement to `finding.scope` — not
"holds under N2 ambient" (positive setup) but "only validated for n <
100" or "assumes the linear regime" (where the claim *breaks* or is
*unproven*). Distinct fields; don't cram a caveat into `scope`.

**State a caveat.**

```python
create {"path": "memory/put", "text": "The three-electron pathway was only validated for n < 100 cycles — long-run behaviour is untested.", "tags": ["kind:caveat"], "link": "me<lemma-id>", "rel": "qualifies"}
```

**Review inherited limits.** Follow the premise chain explicitly and
record in the inference's `warrant` how each caveat affects the conclusion.
Read the linked records before deciding a limit has been addressed.

## See also

- [[precis-finding-help]] — grounded (single-source) lemma
- [[precis-citation-help]] — verified quote + verifier confidence
- [[precis-relations]] — entails/qualifies + the retracts/raises-concern-about pair
- [[precis-provenance-help]] — retraction/correction/concern checks
- [[precis-memory-help]] — kind:lemma/kind:inference sub-kinds, meta.rule/warrant
