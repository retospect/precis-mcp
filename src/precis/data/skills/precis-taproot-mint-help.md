---
id: precis-taproot-mint-help
family: evidence
title: precis — author and mint Taproot claim hubs from a sourced claim
summary: mint a claim hub from a sourced claim, pass the admissibility test before tagging, and search before minting to avoid duplicates
answers:
  - how do I turn a sourced claim into a citable hub?
  - how do I qualify a proposed claim against one passage and mint it?
  - why isn't my sentence admissible as a claim?
  - how do I check for a near-duplicate hub before minting a new one?
  - the paper calls it X but my claim says Y — what do I quote?
  - what does the unsupported-term advisory mean and how do I clear it?
applies-to: finding/put hub-authoring door; precis taproot mint (CLI equivalent)
status: active
tags: workflow, design
kinds: finding
---

# precis-taproot-mint-help — turn a sourced claim into a citable hub

See [[precis-taproot-help]] for what a claim hub is, `fi<id>` vs
`pub_id`, and how citing `[fi<id>]` resolves.

## Claim admissibility — the test before the tag

Extraction order: **admissibility test → mint → notation autofix → dedup
check → park for review.** Runs first, on the sentence, before any
supporter is attached. Skip it and what gets minted is often not a claim
at all (the orphan hubs were bibliography stubs).

**Admissible is not true.** This test and every gate below it check that
a claim is well-formed, sourced, and traceable — none checks whether it
is *correct*: "safe to cite," not "verified."

A sentence earns `TAPROOT:claim` only if it passes all four:

1. **Falsifiable** — asserts a finding some future measurement could
   contradict. Not a definition, not a topic label, not a bibliography
   entry, not "X was investigated", not historical narration.
   - Bad (bibliography entry): "Meir & Wingreen 1992 — Landauer formula
     for interacting electrons."
   - Bad (definition): "NUPACK is a software suite for…"
   - Bad (states a study happened, asserts no finding): "Surface
     interactions between graphene nanobuds and cerium(III) were
     investigated."
2. **Self-contained** — no "the same group", "this work", "as above", no
   dangling comparative.
   - Bad: "The same group demonstrated ultra-sensitive detection of
     vitamins B9 and B12…" — "the same group" refers to nothing once the
     sentence stands alone.
3. **Method-attributed** — the epistemic mode is readable from the
   sentence. Write to [[precis-nanopub-claim-grammar-help]]
   (evidence verb + epistemic mode) at authoring time — it governs the
   sentence's shape from the moment it's written, not just at approve.
   Electrochemistry modes are recognized vocabulary: "Butler–Volmer
   fits", "polarization curves" (and "polarisation"), and "Tafel
   analysis" / "Tafel plots" all count — the last two are one method,
   so either spelling grounds the other when rewording checks the
   pinned passages.
4. **Single assertion** — see [[precis-notation-canon]]'s terseness rule.

An unfalsifiable entry can never be corroborated or contradicted, so it's
inert mass in the graph, not just badly worded.

**Literature-state claims carry an as-of date.** Markers like "only",
"not yet", "never been", "remains challenging" assert what the literature
shows at a time: write "As of 2016, …" (fi176536). Dropping the marker
is the fallback, not the default — it leaves the claim vague and timeless.

**Enforcement asymmetry.** Notation/sentence lint *advises* at mint —
flags, never blocks or rewrites. At approve it *blocks* on the
admissibility and grammar codes above plus every
deterministically-fixable notation code,
including `past-passive` (tense with no result —
[[precis-nanopub-claim-grammar-help]]); judgment-only codes (`two-denominator-solidus`,
`approx-spacing`, `tilde-approximation`, `past-tense`, `present-perfect`,
`formula-ascii-subscript`, `scope-*`, `unsupported-term`) stay advisory
even at approve — nothing mechanical can resolve them. The line is *measured*, not
assumed: a code earns blocking status by dry-running over the whole
corpus at a zero false-positive rate. `hyphen-numeric-range` and
`ascii-x-multiplier` cleared that bar and block; `formula-ascii-subscript`
did not and stays advisory forever.
Authoring stays frictionless; nothing ungoverned reaches *publishable*,
though a hub can sit `candidate` with an advisory flag unresolved.

**The blocking set is scoped by artifact type** — a scope, not a
loosening. A `hypothesis`
does not face `no-epistemic-mode`/`no-evidence-verb`: that pair asks how
a finding was established and a conjecture was established by nothing
yet, so its mode lives in the type plus the mandatory `testable_by`.
`claim` and `composite` face the full set, and an unlisted type inherits
it — the default is strict, so a new artifact type fails closed.

**Expect refusal at approve, not malfunction.** A legacy hub failing
approve is intended: author the sentence properly, don't patch around it.

## When it isn't a claim yet — mint a hypothesis instead

Every rule below assumes you are stating something a source *shows*. If
what you have is a **conjecture** — two findings whose binding nobody has
demonstrated — do not force it into a claim hub and go looking for a
paper that props it up. That is the failure mode: search a corpus this
size hard enough and something supports almost any proposition.

Mint it as what it is: `create {"path": "finding/put", "hypothesis": true}` with
`motivation=` (the inferential leap) and `testable_by=` (the experiment
that would settle it). A hypothesis hub carries **no evidence edges by
type** — motivation replaces grounding, and `motivated-by` edges point at
what provoked it. Full rules: [[precis-nanopub-help]].

Do not read such a hub as an *orphan hub* (the no-evidence-edge
pathology this page's admissibility test exists to stop) — an orphan is a
bibliography entry minted by mistake; a hypothesis has no evidence
because it is a guess, and says so in its type.

## What makes a mintable claim

A hub's sentence is read alone — in other drafts, years later, without its
source paragraph. The bar is therefore stricter than for an inline citation.

**Hard gates — fix or don't mint:**

- **Self-contained.** Resolve every "this / these / it / such" against the
  source passage and inline the referent. A dangling demonstrative is a
  correctness hazard on reuse, not a style nit.
  - Bad: "This strategy has been pursued across the principal families of
    2D materials." (whose strategy?)
  - Good: "Hybridization of fullerenes with 2D materials has been pursued
    across graphene, g-C₃N₄, TMDs, h-BN, and black phosphorus."
  - Temporal/discourse openers count too — "Subsequent(ly)",
    "Previous(ly)", "Further", "Earlier", "In contrast", "Similarly",
    "However", "Also" all point at prose the hub won't carry (e.g.
    "Subsequent DFT-D3 calculations reduced…" — subsequent to what?).
    Inline the referent ("Compared to X, …") or drop the connective.
  - Fixing one found later: `create {"path": "finding/edit", "id": "fi<id>", "title": "<self-contained rewording>"}` retitles the hub in place.
- **A world-claim.** About materials, results, mechanisms — never about the
  literature's habits, the paper's own structure ("we will discuss…"), or a
  bare pointer ("see [12]").
  - Bad: "The properties of these materials are commonly tabulated for
    comparative reference." → not a claim.
  - Salvage rule: when meta-prose wraps real content, extract the
    underlying fact (the specific properties or values being compared),
    not the practice. If the passage states only the practice, don't mint.
- **Literature-state markers need an as-of date.** "only", "not yet",
  "never been", "remains challenging" assert the literature's current
  state — a universal negative one future experiment falsifies and
  nothing verifies, so it rots silently. Pin the date the source
  established it ("As of 2016, …"). Dropping the marker is the fallback
  when no clean date exists, not the default: it erases information and
  drifts toward timeless prose. `fi211523` (undated, fixed by dating) vs
  `fi176536` (dated from the start).
- **One atomic claim per hub — don't hand-bundle.** `conjunct-of` (atom →
  composite) is written only by the automated decomposition pass, run
  through `taproot_backfill` — not hand-authored. Hand-minting from a
  passage that bundles several atomic
  claims? Mint each as its own hub with its own grounded supporter,
  rather than one bundled sentence.
- **Ground on the primary, not the proxy.** If the grounding passage
  attributes the fact onward ("Ganji et al. [15] showed…"), that passage
  is testimony, not the source. Search the corpus for the primary
  (`search {"t": "paper", "author": "…"}`); if held, attach a chunk of it as
  the supporter — seniority then derives it as originator automatically
  — and keep the citing passage as corroborator. If not held, it's a
  chase-finding candidate (`precis-finding-help`), not a hub grounding.
  Same discipline as citing generally, one level stricter — see
  `precis-cite-paper-help`'s "cite the doer, not hearsay."
  A source whose *title* marks it a review/perspective ("…: a review",
  "Recent advances in…") is secondhand by genre — its prose attributes
  findings to the doers it surveys — and now hard-blocks the mint gates
  (`review-source`), even when the quoted passage reads primary. One
  escape: the claim sentence itself declares a synthesis mode ("Review
  synthesis identifies…", "Meta-analysis of…"), which makes the review
  the primary. Remedies: re-ground in the primary, drop the review
  edge, or mint explicitly hanging.

## What makes a mintable claim — soft flags and claim sorts

The extractor returns a `type` per claim (`measurement`, `calculation`,
`definition`, `capability`, `mechanism`, `landscape`); mint persists it
on the hub.
`landscape` means the material is the class the sentence names, not the
paper's subject: "Graphene-fullerene composites are typically made by
mixing", not "we mixed C60 with graphene". Landscape hubs are
consensus-verified, never widened and not publishable as nanopubs — see
[[precis-taproot-hub-edit-help]] "Claim type".

**Soft flags — mint, but expect review:**

- **Specificity.** Carry the number / material / mechanism the passage
  states; strip empty intensifiers ("extraordinary", "remarkable"). A
  capability claim needs its conditions or contrast to have content.
  - Weak: "Graphene can be physically mixed without site-specific
    attachment."
  - Better: "Graphene–fullerene composites can be formed by physical
    mixing, without site-specific covalent attachment."
- **Grounding depth.** One supporter is mintable; definitions and
  landscape/survey claims also want a secondary source (a review) —
  `hub_refine` attaches corroborators when enabled. Abstract-only
  grounding is fine for a definition/existence claim; a measurement,
  calculation or mechanism claim grounded only on an abstract/intro
  chunk also wants the body passage carrying its specifics attached —
  `hub_refine`'s job when enabled, else `create {"path": "finding/link", "rel": "corroborates", "target": "pc<id>"}` manually.
- **Notation.** Claim sentences render as plain text (list views, page
  titles, MCP output) — write formulas with UTF-8 sub/superscripts and
  symbols (`C₆₀`, `g-C₃N₄`, `≈10⁴ cm² V⁻¹ s⁻¹`, `μB`), never TeX
  fragments (`C$_{60}$`, `$\mu_B$`); it feeds the identity hash. Full
  rules: [[precis-notation-canon]].
- **Numeric-value policy** (2026-08-20). A hub's sentence is the citable
  artifact; the source paper's prose is a rendering of it — so a number
  in a hub follows the source's precision, not the draft's:
  1. Prefer the range wherever the source supports a spread, **and state
     what varies** (anisotropy, measurement method, batch/sample, CI) — a
     bare range without its cause is under-specified.
  2. If the source designates a typical value, use typical-plus-range —
     the most informative shape: `≈9 GPa across a reported 9–12 GPa`.
  3. Source gives only a range → state the range alone. Never synthesize
     a typical value; a midpoint is arithmetic, not measurement.
  4. A bare point value is admissible only when the source reports it as
     a point (one measurement, one computed value).
  5. Hubs don't round — rounding is a draft concern (drafts are
     rewritable; hubs destroy precision irrecoverably). Form rules
     (dash, unit placement): [[precis-notation-canon]].

**Sorts of claims** — the bar shifts by sort:

| Sort | Example | Bar |
|------|---------|-----|
| Measurement | "Single-wall carbon nanocones were observed with opening angles of ≈19°, 39°, 60°, 85°, and 113°." | Carry the numbers; one primary source suffices. |
| Calculation | "DFT with PBE predicts an adsorption energy of −0.74 eV for C60 on graphene." | Keep method and model in claim and scope; sort by how the result was obtained. |
| Definition | "The term 'nanobud' refers to structures in which fullerenes are directly bonded to a carbon nanotube or graphene surface." | Coining paper as originator; wants a review as corroborator. |
| Capability | "Graphene–fullerene composites can be formed by physical mixing, without covalent attachment." | Name the conditions or the contrast, else vacuous. |
| Mechanism | "Charge transfer at the C60–nanotube junction alters field-emission behavior." | Name the mechanism, not "plays an important role". |
| Landscape | "Fullerene–2D hybridization has been pursued across graphene, g-C₃N₄, TMDs, h-BN, and black phosphorus." | Most prone to dangling referents; reviews are the right grounding. |

## Near-duplicate refusal at put, and merging twins

When the cascade finds no `same`, a second
check compares your sentence with the nearest hubs (and any hub already
grounded on the same passage — a sibling you minted a moment ago). If
yours is the same as, one component of, or a broader/narrower form of one
of them, the put is **refused** and nothing is minted; the error names the
hub (`fi<N>`) and its sentence, with three options:

- **attach** — re-put the same call with `dedup='attach:fi<N>'`: your
  supporters become evidence on that hub (right when it already states
  your claim, or yours is an atomic piece of its compound).
- **refine** — reword the neighbour (`create {"path": "finding/edit", "id": "fi<N>", "title": "<title>"}`) so the two stay distinct, then re-put. Not offered once the
  neighbour's nanopub row is past `candidate`; the error says so.
- **force** — re-put with `dedup='force'`: mints anyway and records
  `meta.dedup_override={neighbour, verdict, reason}` for the reviewer.
  Use only when the claim really is distinct. It also bypasses a
  dedup-judge outage in either stage, recording `verdict='unjudged'`
  with the error; if the containment stage then names a neighbour in
  the same put, its verdict rides under `dedup_override.containment`
  and the `unjudged` marker is kept for the later re-judge.

`Upstream` with "judge failed … hub not minted" means the judge is unavailable. Pause the mint wave and retry when judging recovers.

Same-passage neighbours (up to 3), and hubs of the same paper whose body
has no embedding yet (up to 3 more; a restatement from another passage
minted seconds ago), also go through the ordinary dedup judge, so a `same`
verdict attaches automatically instead of refusing. In the default
`embedding` mode, an ANN neighbour farther than cosine distance 0.35
gets a `different` verdict before LLM dispatch. Same-passage hits are
always judged, including ANN overlaps. Containment and merge confirmation
still use the LLM router. An identical re-put
(same sentence and scope) converges onto its own hub first and is never
refused. Cost per put: up to 6 extra MEDIUM dedup calls and up to 9
containment calls, typically 0–3.

Found two already-minted hubs that are the same claim? `get {"path": "finding/get", "id": "fi<winner>", "view": "merge-plan", "loser": "fi<loser>"}` shows
the dry-run plan for collapsing the loser into the winner: edges
repointed, edges dropped as redundant (and the winner edge each collides
with), self-loops dropped, and `can_merge` with the refusal reason (a
side past `candidate` cannot merge, for anyone: supersede the duplicate
instead, see the hub-edit skill; nor can a loser whose `disputes` or
`explains` link the winner may not hold). It never writes. To apply it, see
[[precis-taproot-hub-edit-help]] "Merge duplicate hubs".

## Minting at scale — title lint, same-session dedup, waves

**Title lint.** The door refuses a title over 250 characters, and one
whose method token is a bare technique noun. Observed, not exhaustive
(treat as a hint; not every term was re-checked): refused were bare
"Chronoamperometry", "DEMS", "tests" and bare "Gas chromatography";
passed were "measurements", "voltammetry", "DFT", "analysis", "mass
spectrometry" and "Electrochemical measurements". Qualify the technique
with what was measured. Editing a hub title does not re-run the lint.

**Same-session dedup.** The candidate pool can include earlier hubs from
this session when the bounded ANN search or the supporting passage and
paper lookups retrieve them. The paper lookup retrieves only hubs
without a successful body embedding. In `embedding` mode, a measured
ANN distance past 0.35 yields `different` without an LLM call. Candidates
from the passage and paper lookups still go to the judge, even if ANN
also found them. A confirmed match attaches automatically. When placement
returns `new`, a near-duplicate found by the containment check causes
a refusal unless you force the mint. Attach explicitly with
`dedup='attach:fi<N>'`; force
with `dedup='force'` (both are arguments of `finding/put`, e.g.
`"dedup": "force"`). A force can still merge into a fresh own
hub, and files a review todo.

**Mint waves.** Readers only propose hubs; a single root agent mints and
attaches from a ledger of proposals. The dedup judge consumes quota
(each put judges up to about a dozen neighbours), so size a wave against
the quota you have left. On exhaustion a plain put is refused; a force
mints unjudged (`dedup_override` verdict `'unjudged'`, see force above),
so forcing through a long outage can mint duplicates: pause the wave.

**Transient errors.** "connection closed" on a put may have landed: read
back (`search {"t": "finding"}`) before retrying. A LockNotAvailable
clears on one retry.

## Search before you mint — strengthen, don't duplicate

**The mint door now runs this search itself.** `supporters=` mint runs
the same dedup cascade first: a confirmed match attaches your
supporters to the existing hub instead of minting a near-duplicate
("converged onto fi&lt;id&gt; …"); no match mints normally; a risky,
unconfirmed match still mints — a hand-grounded claim is never silently
dropped — but flags a review todo naming both hubs. `dedup=False` skips
the cascade and mints unconditionally (bulk re-puts). `view='similar'`
on a minted hub runs the same query read-only, without minting.

A near-duplicate put is refused (section above). None of
this replaces the judgment call below — the cascade only auto-attaches
on a confident match.

**A hard gate: never mint without searching first.** `pub_id` convergence
is a *content hash* — it catches only byte-identical (post-NFKD)
sentences. Two agents phrasing one claim two ways mint two hubs, each
carrying half the evidence that should have stacked on one. Live
example: `fi191132`/`fi211518` are the same pentagon–heptagon
defect-pair claim, minted independently and never merged.

Before every mint, search the claim sentence you are about to write:

```python
search {"t": "finding", "q": "<the claim sentence>", "status": "*", "mode": "semantic"}
```

With `status=` omitted, the search returns every claim hub, whatever its
lifecycle state, plus the `established` findings. `status='*'` drops the
filter entirely and also returns non-hub `tracing`/`dead_chain` rows.
Either works for dedup. `'*'` returns the most.

If query embedding fails, search retries once in hybrid mode. Inspect any
hits for a duplicate. A response marked `semantic leg skipped` covers only
lexical matches. If those hits reveal no duplicate, repeat the semantic
search after the embedder recovers before minting. Use any retry window
given in the response. If a search returns nothing on a topic the corpus
plainly covers, round-trip a hub you know exists before trusting the empty
result.

## Judge each near hit — attach, reword, refine, dispute, merge

After the search in "Search before you mint", judge each near hit:

- **Same claim, same scope** → *don't mint*. Attach your evidence to the
  hub that exists: `create {"path": "finding/link", "id": "fi<existing>", "rel": "corroborates", "target": "pc<your chunk>"}`. One hub with three
  independent groundings outweighs three hubs with one each — the
  strengthening move, and **the default outcome, not the exception**.
- **Same claim, grounded only ref-level** → attach your `pc<id>` passage,
  sharpening it from paper-level to passage-level grounding.
- **Same claim, your wording is better** → reword in place
  (`create {"path": "finding/edit", "id": "fi<existing>", "title": "<title>"}`; keeps the old
  `pub_id` as an alias, evidence untouched), then attach.
- **Different scope, or your source carries a quantity bound the
  existing hub lacks** → mint, then
  `create {"path": "finding/link", "id": "fi<new>", "target": "fi<existing>", "rel": "refines"}`
  to the coarser one.
- **Your source disagrees with the existing hub's number** → mint, and
  `create {"path": "finding/link", "id": "fi<new>", "target": "fi<existing>", "rel": "disputes"}`.
  Never silently restate someone else's quantity.
- **Two existing hubs are near-duplicates of each other** → merge rather
  than adding a third.

**File `disputes`, not `contradicts`.** `contradicts` is
adjudication-derived (claim-graph disagreement, Part 2 of the disputes
split — spec `me693328`, not built) —
a live one blocks the hub's nanopub mint, and you don't have the
warrant to file it by hand. `disputes` is the free, always-safe move:
"these two claims appear to conflict; someone should look" — it never
blocks either hub, so fire it for any genuine disagreement about the
same system under the same conditions. A different functional, cell
size, fullerene size, or measurement regime is a **scope mismatch, not
a disagreement**: mint independently and flag the tension for a
human, rather than filing `disputes` on sound work that's simply
describing something else.

## Notation canon

Claim sentences are hashed to derive `pub_id`, so spelling is
**load-bearing, not cosmetic** — two spellings of one quantity mint two
hubs for the same claim. Full rules (UTF-8 unit forms, forgiven/
not-forgiven lists, the carve-outs that outrank everything else):
[[precis-notation-canon]].

**`scope` values fork hubs too.** `pub_id` hashes the sentence *plus*
the `scope` object, so an identical sentence under paraphrased scope
values mints two hubs, not one claim with metadata drift. A scope value
is a short controlled term naming the regime — never a paraphrase or
restatement of the sentence; a `scope-free-text` lint warns (advisory)
when one reads like prose instead. The enumerated keys are deliberately
few — `material`, `method`, `pH`, `regime`, `system`, `quantity`,
`substrate`, `temperature` — and an unknown key draws a
`scope-unknown-key` advisory. `pH` scopes an electrochemistry claim by
its measurement conditions (a bare number like `"13.6"`, not prose).

## Mint a claim hub from a claim I've already sourced {write}

Use `supporters=` with a claim you have already grounded in paper
passages. Use directed mint to qualify a proposed claim against one
passage. `cited_in=` and `wants=`+`provenance=` register findings for
sourcing (see [[precis-finding-help]]). Mixing modes errors.

```python
create {"path": "finding/put", "title": "Pd/C catalyzes Suzuki coupling at room temperature.", "scope": {"material": "Pd/C"}, "supporters": [{"paper": "pa5", "source_handle": "pc293"}]}  # -> "claim hub fi<id> …" — cite it as [fi<id>]
```

`supporters` is a list of `{paper, role, source_handle}`: `paper` is the
supporting paper (its `pa<id>` handle, cite_key, or pub_id — a patent
handle also resolves); `role` is `establishes`|`corroborates` only —
`primary` is not a role and is refused, omit it (the default is
`corroborates`); **`source_handle`
is the grounding `[pc<id>]` paper chunk and you should always supply
it** — it lands on the edge as `src_chunk_id`, so the edge cites the
passage (`pc<id>`), not just the paper (`pa<id>`). List the same paper's
different supporting passages as separate supporters (same `paper`,
different `source_handle`) to attach the whole set. Mints the hub (or
converges onto an existing one for identical claim content, via the
content-hash `pub_id`) and attaches each supporter's evidence edge
idempotently — a repeated `finding/put` of the same spec attaches nothing twice (the
dedup key includes the grounding chunk). Cite the resulting `[fi<id>]`
afterward.

`tags=`, `link=` and `rel=` on the same `finding/put` are written with the hub —
no follow-up `finding/tag` or `finding/link` call. They land on the hub the response
names, which on a converge is the matched hub; the response's
`applied to fi<id>: …` line says which. A bare `link=` takes `cites`.
`rel='refines'|'explains'|'disputes'|'conjunct-of'` needs a claim hub as
`link=`. Refused before anything is written: a `link=` that resolves to
nothing, an evidence role as `rel=` (evidence goes in `supporters`), and
a `STATUS:` or `TAPROOT:` tag (the mint sets both).

**Read the mint response's lint blocks — the top one is a promise, not
a suggestion.** A fresh mint appends
`mint-preflight will REFUSE these (reword before approve)` whenever the
sentence names no epistemic mode (`no-epistemic-mode`) or runs past 250
chars (`over-long`): both hard-block approve, so reword immediately
(`create {"path": "finding/edit", "id": "fi<id>", "title": "<title>"}`) instead of leaving a
hub that fails every preflight as written. The
`lint (advisory, hub already minted)` block beneath is softer —
notation and scope flags the reviewer also sees, nothing more.

**Don't have a chunk handle? Search for one — don't fall back to
ref-level.** Whatever paper you happen to be holding is not the corpus.
Query the whole corpus for the passage that carries this claim's
specifics, then ground the edge on what you read:

```python
search {"t": "paper", "q": "<the claim's most distinctive phrase>"}
search {"t": "paper", "q": "<claim terms> <the technique you'd expect>"}
get {"path": "paper/get", "id": "pc<id>"}  # read it before you attach it — excerpts are clipped
```

Two queries, because the passage naming a *method* often doesn't repeat
the claim's wording. Search is hybrid lexical + semantic over the whole
corpus, so a rare token (a compound name, a number, a DOI) ranks high —
quote the most distinctive phrase you have. [[precis-check-source-help]]
is the full find → read-surrounds → judge loop; run it before attaching,
not after.

## Qualify a proposed claim against one passage {write}

```python
create {"path": "finding/put", "mode": "directed_mint", "proposed": "The reported treatment reduced wear under dry conditions.", "source_handle": "pc293"}
```

Use a live body chunk handle from a paper (`pc`), patent (`pk`), EDGAR
filing (`ec`), or datasheet (`dk`). Pass optional `demand=` in `args`
to record the requesting task handle on the hub.

The call previews qualification and placement without writing. Review the
qualified wording and verbatim quote. When ready, repeat the call with
`"apply": True` in `args`. Apply re-qualifies against the live passage.
An unsupported proposal stops before placement. A placement marked
`needs_review` files a review todo on apply.

## The paper calls it X, your claim says Y — quote the definition too

A signed hub carries only its quoted passages. If your claim uses a term
the passages don't, a third party reading the artifact cannot get from
one to the other. fi191121 reads "…a C60 nanobud on a semiconducting
(10,0) single-walled carbon nanotube…"; both grounding quotes say only
**CNB100**, the label the paper coins for exactly that system. The
equivalence is real and the claim is correct — but the sentence that
says so sits two paragraphs earlier, unquoted, so the artifact cannot
show it.

**The bridge is a quoted passage, not a table.** Do not keep a
synonym list or translation table anywhere: "CNB100 = C60 on (10,0)
SWCNT" asserted on our authority is unsigned, unsourced, and silently
wrong the first time another paper uses the label differently. The
paper's own definition sentence *is* the evidence for the equivalence;
quoting it makes the claim carry its translation, signed and scoped to
the paper that coined it.

The advisory `unsupported-term` lint (approve page, beside a passing
claim-sentence gate) names each notation-shaped claim term — a label
like `CNB100`, an index pair like `(10,0)`, a formula like `C₆₀`, a
hyphenated label like `UiO-66` — that appears in no quoted passage and
not in the source's title. Ordinary words never trigger it. It never
blocks: a claim that deliberately generalizes past the quote's literal
wording is sometimes exactly right, and the reviewer decides. When it
fires and the term is the paper's own coinage:

1. Find where the paper first uses the label — the definition is at
   first use, often a figure caption or the methods opening. Search on
   the label, not the claim wording:
   `search {"t": "paper", "q": "<label>", "scope": "pa<id>"}`, then read the
   hit (`get {"path": "paper/get", "id": "pc<id>"}`). Search, don't scan: the same paper may
   write `$C_{60}$` in one passage and `C60` in another.
2. Attach that passage as a further grounding of the same paper —
   another supporter entry with the same `paper` and the defining
   `source_handle`, or `create {"path": "finding/link", "id": "fi<id>", "rel": "corroborates", "target": "pc<id>"}` on an existing hub.
3. Re-run the dry-run; the advisory clears once the defining passage is
   in the grounding set.

If the term is a community synonym with no defining passage (SWCNT vs
SWNT), reword the claim to the paper's own spelling — the hub is read
alone, and the source's spelling is the one a reader can check.

(This is the upstream direction — a claim being minted against its
passages. `precis-claim-fidelity-help` governs the downstream one, draft
prose restating an existing hub.)

## Mint a claim hub — link what you find, and the batch CLI {write}

**What you link is what the next agent can see, and that is a smaller
world than you think.** Measured over the live claim cohort
(2026-08-24, n=60): of the claims that no later pass could repair —
every one rejected for having no honest technique available — **83% had
a usable passage sitting in the corpus, unlinked**, and *none* failed
because the corpus lacked the source. The rest were claims no instrument
establishes (design rules, recited constants, combinatorial results),
not gaps in coverage. The rate did not depend on whether the hub's
existing evidence was a read passage or a bare paper reference, so this
is not about edge granularity: each of those passes could only read what
was already attached, and inherited the link set as the boundary of the
knowable. Naming the passage at attach time is far cheaper than
reconstructing it later.

**"I found nothing" is only true if you searched, with a search that
works.** Absence in the linked set is not absence in the corpus — the
two are different claims and only the second justifies giving up on a
hub. An earlier pass over this same cohort put the rescuable fraction at
70% with 3% absent; those numbers were an artifact of a silently
degraded embedder, and the honest figures above are what a working
search returns. Before you conclude a passage does not exist, confirm
your search can find one that does.

The `precis taproot mint` CLI is the batch equivalent — many claims
from one spec file:

```bash
precis taproot mint --spec spec.json
precis taproot mint --dry-run --spec spec.json  # resolve + report, write nothing
```

`spec.json` is a JSON array of `{sentence, scope, supporters}` — same
shape as the `finding/put` call above, one entry per claim.

## Change a hub that already exists — evidence, wording, sharpening, merging

See [[precis-taproot-hub-edit-help]].

## See also

- [[precis-taproot-help]] — what a hub is; citing [fi<id>]
- [[precis-taproot-hub-edit-help]] — attach evidence, reword, sharpen, or merge an existing hub
- [[precis-notation-canon]] — claim-sentence notation rules
- [[precis-nanopub-help]] — mint gates + publish pipeline
- [[precis-nanopub-claim-grammar-help]] — claim-sentence grammar (epistemic mode, evidence verbs, tense)
- [[precis-finding-help]] — non-hub finding modes
