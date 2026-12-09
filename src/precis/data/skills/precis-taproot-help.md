---
id: precis-taproot-help
family: evidence
title: precis — the cross-paper claim-evidence graph (Taproot)
summary: claim hubs (finding tagged TAPROOT:claim) aggregate many papers as typed evidence edges; [fi<id>] is a living citation that resolves to the current best originator(s) — find a hub, read its evidence, cite it
answers:
  - how do I search for an existing claim hub before minting a new one?
  - what does a bare [fi<id>] cite resolve to?
  - what's the evidence model behind a claim hub — how is it graded?
  - which taproot features are live vs still dark?
applies-to: get/search (kind='finding', tags=['TAPROOT:claim'], view='evidence'); citing [fi<id>] in prose
status: active
tags: orientation, design
kinds: finding
---

# precis-taproot-help — one claim, many papers, one citable hub

**Taproot** is the cross-paper evidence graph: instead of fifty papers
asserting the same fact as fifty disconnected citations, they converge
on one **claim hub** — a `finding` tagged `TAPROOT:claim`
(`STATUS:canonical`), the canonical node for that world-claim, citable
as `[fi<id>]`.

**`fi<id>` vs `pub_id`.** `fi<id>` (kind+serial, same family as
`pc`/`dc`/`me`) is the handle you write when citing a hub. `pub_id`
(a 6-char base32 content hash, e.g. `tbx2hd`) is the internal
mint-time dedup key — identical claim text always hashes to the same
`pub_id`, so concurrent mints of the same claim converge on one hub.
Both resolve to the same hub; `[fi<id>]` is the one to author.

**Citing a hub** — stay in this file. **Authoring, minting, or
merging one** → [[precis-taproot-mint-help]]. **Converting a draft's
legacy `[pc<id>]`/`[pa<id>]` cites into hub cites in bulk** →
[[precis-taproot-backfill-help]].

## Qualify a proposed claim against a passage {write}

Use `create {"path": "finding/put", "mode": "directed_mint", "proposed": "<claim>", "source_handle": "<handle>"}`
with a live body chunk as `source_handle`. Paper (`pc`),
patent (`pk`), EDGAR (`ec`), and datasheet (`dk`) chunks are supported.
Optionally pass `demand` to record the requesting task. Review the
preview's qualified wording, quote, and placement, then repeat with
`apply=true` to re-qualify and apply. See
[[precis-taproot-mint-help]] for examples and outcomes.

## Find a claim hub to cite
## Search for existing claim hubs before minting a new one

```python
search {"t": "finding", "tags": ["TAPROOT:claim"]}  # every claim hub
get {"path": "finding/get", "id": "fi42", "view": "evidence"}  # direct and inherited evidence, plus open disputes
```

A hub surfaces in the **default** `finding` search — no `status=`
needed; the default cohort unions hubs in by their `TAPROOT:claim` tag
alongside `established` chase findings.

## The evidence model — typed, graded, cross-paper

Papers attach to a hub as one of three typed edges (ADR 0073):
`establishes` (originator), `corroborates`, `contradicts`. A live
`contradicts` edge touching the hub blocks its nanopub mint, from ANY
counterpart ref kind and either direction — post-split (spec
`me693328`), source-kind no longer
filters the gate, since `contradicts` is now adjudication-derived only
(Part 2, not built) and is itself the warrant for blocking. A milder,
non-blocking disagreement — an unadjudicated hunch, a review critique, a
possible scope mismatch — files `disputes` instead, which never fires
the gate regardless of source kind ([[precis-nanopub-help]] has the
scope). The originator (★) is **derived at read time**,
not stored — whichever supporter(s) the *other* supporters' citations
converge on (`src/precis/taproot/seniority.py::derive_evidence`, over
the held `cites` graph). No intra-supporter citation edge held → every
supporter stays `corroborates` (never guessed).

**A setup mismatch never counts as support.** A support edge whose
recorded verdict says `same_setup: false` (on the edge meta or its
`widen`/`reground`/`inbound_ground` verdict) is excluded before the
seniority split, even with `support: yes` — so the citation fallback
cannot revive it either. The evidence view lists it on an `excluded
evidence (not counted as support)` line with rule `setup mismatch`. A
missing comparison stays unknown, not a mismatch.

Attaching evidence from a paper tagged `multi-article` (one stored body bundling several articles) succeeds but the response carries an advisory: confirm the cited passage's page carries that paper's own title or DOI before relying on the edge.

## The evidence model — conflict search and inbound grounding

**Every hub hunts its own opposition.** One sweep, three doors, one
switch (the `conflict_search` service stays dark until you ask a human
operator to give it a priority; read whether it is lit now under
**Dark switches** in `get {"path": "skill/get", "id": "precis-status-help"}`).
The sweep: LLM-negated paraphrases of the claim are ANN-searched over
paper/patent/hub passages ("X has no effect" sits far from "X enhances"
in embedding space), the hits are verify-budgeted by `paper_rank` with
a reserved floor for low-prestige sources, and a confirmed opposing
passage is filed as a `disputes` edge (`meta.via='conflict_search'`).
The doors: the `conflict_search` worker pass walks every hub whose
ledger is missing or from an older method version (the retro
backfill); minting a hub queues a `conflict_sweep` job for it (swept
shortly after it exists, no nanopub intent needed); the claim approve
page queues a `refresh` sweep when the ledger is missing or stale. The
hub's `meta.conflict_search = {version, at, candidates_checked,
disputes_filed, covered}` is the coverage ledger — "no known conflict
as of `at`, method `version`" is a checkable statement, not silence;
`covered` lists every verified passage (`{ref_id, kind, handle,
verdict: disputes|no-conflict}`), and a re-sweep at the same version
never re-verifies one of them. A missing ledger says nothing about
opposition in either direction. The backfill pass sweeps dense topic
neighbourhoods first (`PRECIS_CONFLICT_SEARCH_COHORT_ORDER`, `dense`
default / `ref_id` escape hatch). A `disputes`-verdict covered row can
be counter-minted from the claim review page — the passage's claim
becomes its own hub through the directed-mint path and the pair gets a
`disputes` edge; the row's `counter_hub_ref_id` records it. By hand:
`create {"path": "job/put", "job_type": "conflict_sweep", "params": {"hub_id": "<fi id>", "refresh": true}}`; coverage over the corpus is
`conflict_search.coverage_counts()` (swept/total at the live version).

**A new paper is checked against the claim set as it lands.** The
`inbound_ground` worker pass (dark until enabled; state under
**Dark switches** in `precis-status`) takes each paper whose
body just finished embedding, ANN-matches its passages against the
claim-hub index (top-k hubs, default 5), verifies each near pair with
the shared chase verifier (capped per paper) and writes the verdict:
support (never with `same_setup: false`) → a chunk-grounded `corroborates` edge born certified
(`meta.verified_by='inbound-ground'`), a same-setup contradiction → a
non-blocking `disputes` edge (`meta.via='inbound_ground'`), neutral →
the hub's rejection memo only. No citation path is needed. The paper
carries an `INBOUND_GROUND:<version>` tag once grounded; its
`ref_events` row (`source='inbound_ground'`) says how many hubs matched
and were verified.

## How older papers are checked against claims

Ask a human operator to enable `inbound_ground_backfill` to cover papers
older than the recent intake window. The pass visits canonical finding
hubs and live `TAPROOT:claim` memories in quest priority order, with fewer
evidence sources first within a priority. It ranks unchecked papers by
their nearest embedded body passage and uses the local verifier.

Each verdict commits with its pair watermark. A restart retries any
unfinished pair and skips claims whose candidate lists were exhausted.
Both passes share a UTC-day token budget. The backfill also limits pair
attempts per run.

## The evidence model — composite hubs

**A composite hub holds no direct evidence.** When a claim decomposes into
several atomic sub-claims, the bundling sentence gets its own hub — cite-able,
but attach-only-through-atoms: `finding/link` with `rel` `establishes`,
`corroborates` or `contradicts` onto a composite
hub raises. Attach evidence to the atom hub the passage actually supports
instead — `get {"path": "finding/get", "id": "fi<id>", "view": "links"}` lists a composite's `conjunct-of`
atoms. A minted composite's `meta.composite_source` says who wrote the
sentence: `model` (the extraction model's own bundling sentence) or `coerced`
(the model gave 2+ atoms but no composite, so the source sentence stood in).
Absent on hubs minted before the marker.

A composite's **trust** is derived, not absent: worst-of its atoms' own
trust states (`taproot/trust.py::_composite_trust`, status `hub-composite`)
— `get {"path": "finding/get", "id": "fi<id>", "view": "evidence"}` shows a trust label with no direct
edges underneath, the expected depth-1 rollup, not missing data.

## The evidence model — edge grounding

**Edges are chunk-grounded.** An evidence edge names the *specific
passage* that supports the claim: supply a supporter's `source_handle`
(a `[pc<id>]` paper chunk) and the edge stores `pc<id>`-granular, so the
link graph — every reader on it (the finding's link table, the citation
tree) — resolves to that passage, not just the whole paper. Two distinct
passages of one paper become **two edges** ("the set of chunks that
support this point"). Omit `source_handle` and the edge falls back to a
coarse ref-level `pa<id>` — the whole paper, no passage — exactly what
makes a claim tree hard to walk. Always ground the edge when you know
the chunk. The evidence view's `passages` column prefers passage handles
and falls back to whole-source handles (a direct patent row covers its
family). It reports inherited evidence by conjunct and shows a
`contradicts` section when there are contradictors. Open disputes have
their own section, with a shown/total count and a `view='links'` pointer
when capped. See
`precis-fisheye-help`'s Claims group (`fisheye+1hop` on
prose that cites a hub) for the read-time render.

**Patent evidence grounds in description text, not legal claims.** A
patent's claims section defines legal scope, not empirical support
(the vocabulary taxon "world-claim vs legal claim", under tn559460) —
`hub_refine`'s discovery leg drops legal-claim blocks before Verify, so
the automated corroborator search never surfaces one. A discovery-side
filter, not an attach-time guard: hand-attaching via `finding/link` still
means picking a description/abstract passage yourself.

**A prophetic patent example only ever corroborates.** When an evidence
edge's grounding chunk is a patent paragraph the `patent_example` axis
tagged `PATENT_EXAMPLE:prophetic` — present/future/modal tense, proposed
rather than performed (US patent convention) — `attach_evidence` appends
a fixed caveat to `meta.caveats`: `"prophetic example (proposed, not
performed) — corroborates at best"`. Injected at the single
evidence-edge choke point, never by the verify LLM, so every
prophetic-grounded edge carries it regardless of caller. A worked
example (past tense, performed) and any untagged patent chunk get no
caveat — a downgrade signal, never a hard exclusion.

## Cite a claim hub — the living citation
## What does a bare [fi<id>] cite resolve to?

A bare `[fi<id>]` resolves, in a draft, the fisheye reference ring,
and the draft export, to the hub's **current** derived `establishes`
originator(s) — freshly re-derived on every render (ADR 0074). A
later-discovered originator or a hub merge improves the cite on the next
render; no re-cite.

With no derived originator it follows the citation standard (cite the
originating primary plus up to 2 independent confirmations, never every
paper that mentions the result): among corroborators that are
passage-grounded, `support: yes` and integrity-clean, the earliest
non-review (title/journal heuristic) plus up to 2 later ones sharing no
author with it; a review only when no primary exists; with nothing
grounded and verified, the single earliest corroborator (noted
unverified); no supporter at all stays in-flight. `get {"path": "finding/get", "id": "fi42", "view": "evidence"}` shows which tier fired under "citation fallback".
`precis resolve` (the standalone `.tex`/`.md` CLI, not draft export)
still keys on the content-hash `[<pub_id>]` form instead — same
resolution, different token.

Pin it when you know better than the derivation:

```text
[fi<id>>pa5,pc293]   # replace — cite exactly these handles
[fi<id>+pa5]         # supplement — derived originators plus these
```

A `pc<id>` (paper-chunk) handle pins a passage but resolves to its
parent paper's cite_key. A **replace** pin that diverges from the
current derivation prints a stderr advisory; `--strict-pins` promotes
that to a CI-gate exit 3. A **supplement** pin never fires the
advisory (it's purely additive).

**One paper chunk can ground more than one claim hub.** A chunk that
asserts two distinct claims can supply evidence to two different hubs
— so a given `[pc<id>]` handle doesn't map to a single `[fi<id>]`. Pick
the hub for the specific claim your sentence makes, not just "the hub
near this chunk."

**Atom vs composite — same rule, one level up.** When a claim decomposed
into a bundling **composite** hub over several atomic hubs (`conjunct-of`,
above), cite the atom when your sentence asserts just that one conjunct;
cite the composite only when your sentence genuinely restates the bundled
claim as a whole. `get {"path": "finding/get", "id": "fi<id>", "view": "links"}` lists a composite's
`conjunct-of` atoms if you need to pick among them.

**If a cited `[fi<id>]` errors "not a TAPROOT:claim finding":** the
finding either never was a hub, or was demoted to `TAPROOT:review` — a
2026-08-04 axis-pass race (fixed), but pre-fix casualties exist. Check
its tags (`get {"path": "finding/get", "id": "fi<id>"}`); if the sentence is meta-prose it was
never a claim — mint a proper hub on the grounding passage
([[precis-citation-help]]) and cite that instead; if it passes
[[precis-taproot-mint-help]]'s "Claim admissibility" rubric, restore the
`TAPROOT:claim` tag
(`create {"path": "finding/tag", "id": "fi<id>", "add": ["TAPROOT:claim"]}`).

Evidence beyond what's agent-minted stays sparse for now — the
forward-chase passes that auto-discover corroborators run dark by
default; hub mint, evidence attach, reword- and rescope-in-place, seniority
derivation, living-citation resolve, and the fisheye Claims ring are
all live today. See [[precis-taproot-mint-help]] for the write
contracts and [[precis-taproot-backfill-help]] for bulk `[pc]`/`[pa]`
conversion.

Two maintenance passes keep hubs groomed: `chase_trigger` marks a hub
`TAPROOT_DUE` when a freshly-embedded near-paper chunk lands (so
`hub_refine` re-grounds it), and `hub_tagline` backfills a pithy 3-6
word tagline on hubs missing one (`refs.meta['tagline']`). A live hub
missing its `finding_body` embedding — the index claim dedup retrieves
over — is the watchdog `claim_hub_dedup_index` check; outstanding chase
findings with no new evidence edge are `taproot_edges`
(`precis-health-digest-help`).

## Regrounding a hub — the `reground_claim` job

`reground_claim` (see `precis-job-types-help`) re-audits claim hubs. Its
`mode` param picks the pass:

- `reground` (default) — audit/prune proxy evidence and re-discover deeper
  primaries, per hub; pruning stays dark unless `prune` is passed and the
  rubric-eval interlock is open.
- `verify` — read-only diff of intent vs committed edges; `repair=true`
  applies the delta adds-first. No LLM.
- `retire-prose` — rewords the draft sentences citing a retired hub from its
  `reground_verdict` proposal. No LLM; needs `authorize_retire` plus the
  per-hub vetting tag. A refused hub is an event, not a failure; an
  ambiguous citation is skipped for the frontier pass.
- `external-worklist` — read-only, scope-free list of mined unheld DOIs with
  draft-citer demand. It never puts; acquisition stays a human decision.

## See also

- [[precis-taproot-mint-help]] — author, mint, sharpen, merge a hub
- [[precis-taproot-backfill-help]] — convert a draft's [pc]/[pa] cites in bulk
- [[precis-fisheye-help]] — Claims explosion in the reference ring
- [[precis-finding-help]] — finding lifecycle, chase, the evidence view
- [[precis-citation-help]] — the four-step cite procedure (hubs only), write side
- [[precis-draft-help]] — authoring prose that cites hubs
- [[precis-nanopub-help]] — mint gates + publish pipeline
- [[precis-nanopub-claim-grammar-help]] — claim-sentence grammar (authoring-scope)
