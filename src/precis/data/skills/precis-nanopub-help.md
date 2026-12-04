---
id: precis-nanopub-help
family: evidence
title: precis — publishing claims as signed nanopubs (view='nanopub' + mint pipeline)
summary: finding/get with view='nanopub' renders a claim hub as TriG — a draft pre-mint, the exact signed bytes post-mint; view='mint-preflight' runs the real gates read-only; an agent may propose a hypothesis but the mint pipeline (approve → sign → anchor → publish) stays human-driven
answers:
  - how do I check whether my claim has been published as a nanopub?
  - what publish state is this claim hub in?
  - can I mint or sign a nanopub myself as an agent?
  - how do I propose a hypothesis for a human to review?
  - how do I record a rejection of a hypothesis I proposed?
  - how do I check my payload against the mint gates without approving?
  - how do I reopen a claim for review or stage a successor?
  - why does a claim hub show as unmintable?
  - what does the OpenTimestamps (OTS) anchor prove, and when does a signed nanopub count as anchored?
applies-to: finding/get (view='nanopub'|'mint-preflight'|'publish-preflight'); finding/put (hypothesis=true); reading publish state
status: active
tags: [workflow, troubleshooting]
kinds: [finding]
---

# precis-nanopub-help — the published identity of a taproot claim

A reviewed taproot claim can be **minted** as a nanopublication: a
signed, content-addressed TriG artifact (trusty URI under
`https://w3id.org/np/`) whose provenance carries only universal anchors
— the source's DOI (or, for an SEC filing, its accession number and archive
URL), `pdf_sha256` of the exact quoted copy (none for an HTML filing), a
verbatim quote, and a
normalized `searchSnip` that locates the passage in any copy. Taproot
stays authoritative; the nanopub is the frozen published form.

## What an agent can do

The web approval page's open questions show stored disputing passages,
support verdicts and reasoning when available. Below them, the
conflict-search coverage panel reads the hub's `meta.conflict_search`
ledger as a statement — "no known conflict as of <date>, method
v<n>, N passages verified" with the covered passages — or says the hub
was never swept / was swept under an older method / more than 90 days
ago. The page never runs the search itself. All of this is advisory, never
an approval veto; missing results do not establish that no opposition
exists. Details: [[precis-taproot-help]].

- `get {"path": "finding/get", "id": "fi<id>", "view": "nanopub"}` — the TriG
  rendering. Pre-mint you get an **unsigned draft** (placeholder URI,
  `#` status comments; missing grounding is flagged, not invented).
  Once signed you get the **exact frozen bytes** plus a comment header
  naming the trusty URI and where the authoritative copy lives.
- Read the header's publish state: `candidate → reviewed → signed →
  anchored → publishing → published → superseded/retracted` (`rejected` off
  `reviewed`). A hub with a live `contradicts` edge renders an
  UNMINTABLE warning — disputed claims are visible internally,
  unpublishable externally, until adjudicated by artifacts. A
  **frozen** (signed/published) hub that newly acquires a live
  `contradicts` edge also raises `nanopub-demote/contradicted-frozen:<hub>`
  (warn) — the freeze stands, but the claim needs a successor or a
  dispute adjudication before it can be read as settled.
- `get {"path": "finding/get", "id": "fi<id>", "view": "mint-preflight"}` — run the
  **real** mint gates read-only and get the violation list back. Pass a
  candidate envelope as the argument `payload`; omit it and the hub's
  frozen payload, else its parked proposal, else a payload **derived from
  the hub's chunk-grounded evidence edges** (the approve-form prefill:
  per pinned chunk, a claim-relevant quote plus a unique snip) is gated
  instead, and the derived passages are printed. A hub with only
  paper-level edges derives nothing; attach with
  `supporters=[{paper, source_handle:'pc<N>'}]`. An explicit payload
  overrides: `{passages:[{chunk_id:int, doi, quote, snip}], fields,
  llm_models}` (`fields` is never derived). No state change. Use
  this instead of reimplementing the gates locally — a hand-rolled
  mirror rots silently the moment a gate changes.
- **Propose a hypothesis** — see the section below. The one artifact
  type an agent can originate; minting, signing, anchoring, sign-off,
  and publishing stay human-only (the `/nanopub` web
  surface) — an attesting signature ties to the signer's own ORCID iD, so there
  is no way to attest as the machine.

## Hypothesis — the artifact type an agent can originate

Five artifact types exist: `claim` (an atomic finding, grounded in a
verbatim passage), `composite` (a conjunction of already-signed atoms),
`hypothesis`, and the two human-set non-empirical types `report` and
`definition` ([[precis-nanopub-types-help]]). A hypothesis asserts a **conjecture**, so by
definition it has no supporting passage — the gates reject a hypothesis
that arrives carrying one. What it carries instead is `motivation`
prose naming the inferential leap and `testable_by` naming the
discriminating experiment, *"what separates a conjecture from vibes"*.

Reach for it when two findings suggest a binding nobody has
demonstrated. A worked case: a composite
**failed** its commensurability gate (every clause mapped but the binding
was unearned), so it was re-minted honestly as a typed Hypothesis. A signed, timestamped hypothesis is a
priority claim on an idea. The sentence stays declarative and unhedged
— epistemic status lives in the *type*, so a later confirming claim can
carry the same sentence and converge on the same content address.

Because status lives in the type rather than the prose, it is **read from
the DB at render time, never written into the text**. A hypothesis cite is
a plain `[fi<id>]` on disk but renders with its own sigil at every cite
site, and `motivation`/`testable_by` render as a falsification line in the
agent-facing finding view, the draft fisheye and `/claim`. Precedence is
**refuted → hypothesis → canonical → pending**: a refuted hypothesis renders
red, since do-not-repropose outranks the epistemic mark. Nothing needs
rewriting when a hypothesis is later refuted or promoted.

```
create {"path": "finding/put", "title": "<claim sentence — same grammar as any claim, see below>", "hypothesis": true, "motivation": "<what each source established; which transfer is unproven>", "testable_by": "<the measurement that would settle it either way>", "motivated_by": ["pc293", "fi1234"], "llm_models": ["claude-fable-5"], "from_memory": "me4567"}  # >=2 independent sources (papers/structures/pathways); required: the model id(s) authoring this              # optional: the note it came from
```

## Hypothesis — the mint door's rules

Rules the door enforces:

- **≥2 independent motivating sources.** Each distinct paper, patent,
  measured `structure`, and `pathway` counts as one source. A claim hub
  contributes the sources behind its active evidence edges. Two claim
  hubs grounded in the same single paper count as one source.
- **Papers, patents, claim hubs, measured structures, and pathways only** — a memory
  is something you thought *with*, not a source an artifact can cite (name
  it in the `motivation` prose instead); a quest is a container, not an
  observation.
- **`llm_models` is required** — the model id(s) you are running as (plus
  any co-authoring model). It freezes into the envelope at approve and
  lands as `precis:llmModel` in the signed pubinfo: a machine-written
  artifact attributes its machine author. This holds for ANY payload an
  agent drafts, not just this door — the `llm-attribution` gate refuses
  an agent-parked payload without it, at approve, sign, and
  `mint-preflight` alike.
- Naming a passage (`pc<id>`) rather than a whole paper records *which*
  passage provoked the conjecture, as a chunk-granular `motivated-by`
  edge. Those edges are motivation, never support: evidence refinement is
  deliberately blind to them, because widening a guess by searching for
  evidence that agrees with it is a confirmation engine.
  Zero `corroborates` or other evidence edges on a hypothesis hub is
  expected even when the conjecture is well motivated.
- The sentence faces the blocking lint, **minus the epistemic pair**.
  `no-epistemic-mode` and `no-evidence-verb` ask how a finding was
  established, and a conjecture has no answer — so naming a technique in
  the sentence would name one that never ran. Put the discriminating
  experiment in `testable_by` instead, which the door requires anyway.
  Everything else still applies: one falsifiable assertion, no author
  names, no dangling reference, terminal period, UTF-8 canon.

The door **prepares**; it never approves. It lints the sentence first
and refuses without writing anything if it fails, so a rejected
proposal leaves no hub behind for a human to clean up. On success it
mints the hub, attaches the motivation edges, and parks the prepared
envelope so the human's approve form comes pre-filled. Confirm with
`view='mint-preflight'`, which runs the full gates (not just the
sentence) against what you parked.

**Sharpening.** `motivation=`/`testable_by=` aren't frozen at mint: while
the claim is unsigned (`candidate`/`reviewed`), `create {"path": "finding/edit", "id": "fi<N>", "testable_by": "<testable_by>"}` (and/or `'motivation': …`) patches the parked
envelope and keeps the prior wording in `meta.testable_by_history` /
`meta.motivation_history`. An unsigned review reopens in place and consumers
are flagged/listed for re-review. For a signed or anchored claim, clear the
frozen review using the appropriate operation below before sharpening.

## Reopen or stage a successor

- Reviewed or signed before anchoring:
  `create {"path": "finding/edit", "id": "fi<N>", "reopen": true, "reason": "<why>"}`.
  The row returns to `candidate`. The audit records the reason and any
  voided signature reference. The stored signed bytes remain immutable.
- Anchored and unpublished:
  `create {"path": "finding/edit", "id": "fi<N>", "supersede": true, "reason": "<why>"}`.
  The old row becomes `superseded` and a linked candidate is staged.
  Its eventual artifact cites the predecessor with `npx:supersedes`.

During registry publication, wait for it to resolve or ask a human to
reconcile. For an externally published claim, ask a human to retract.
Review and signing remain separate from these edits. Signing stays human.

## Record a rejection

To record a rejection, first create the ruling, then link and stamp the hypothesis.

1. Mint an ordinary sourced finding for the negative ruling. State what was
   run and what it showed, set `cited_in` to the source chunk, and confirm
   the chase established the finding. See [[precis-finding-help]].
2. Link the hypothesis to the ruling with
   `create {"path": "finding/link", "id": "fi<hypothesis>", "rel": "retracted-by", "target": "fi<ruling>"}`.
   Use `rel='superseded-by'` when the ruling is a successor that settles
   the same ground.
3. Stamp the hypothesis with
   `create {"path": "finding/tag", "id": "fi<hypothesis>", "add": ["STATUS:refuted"]}`.
   This closes it on the serving quest's gap list and excludes it from
   default search.

Read the do-not-repropose ledger with
`search {"t": "finding", "status": "refuted"}`. This explicit status opts in
to refuted findings, which `status='*'` still excludes.

## Report and definition types

Non-empirical hubs (a company says X; a term means Y) use the human-set
types `report` / `definition`, set only as `artifact_type` on the approve
payload — agents cannot create them and must not propose one to get past a
lint failure. Rules, gate slugs, genre lists: [[precis-nanopub-types-help]].

## Mint gates (why a claim you drafted may not mint)

**Admissible is not true.** Every gate below checks that a claim is
well-formed, sourced, and traceable — none checks whether it is
*correct*. A hub that clears every gate has passed admissibility, not
verification; read "mintable" as "safe to cite," never as "confirmed."

Layer-A validators run at approve and again at sign; the common
failures an extraction agent can avoid up front:

- **Primary sources only** — grounding whose chunk lives in a
  references list / related-work / prior-art / background section is
  hearsay and rejected, even when the quote checks out. Cite the paper
  that DID the work; if only a secondhand mention is held, the claim
  stays *hanging* (mintable, unpublishable) while the original is
  hunted.
- **No source, no atom** — every claim needs its own verbatim quote
  plus a snip that matches uniquely in the paper's stored text. Snip
  contract: single-spaced lowercase ASCII letters/digits/hyphens
  tokens (~8 words), matching exactly once across the paper's body
  chunks.
- **Source identity must be clean** — `source-identity` refuses a cited
  paper with a placeholder title (`Untitled`, `foo.doc`) or a
  title/body- or registry-mismatch flag; repair the paper row first.
- **Quantities carry bound semantics** — `exact` / `upper` / `lower` /
  `approx-range`; "up to 400:1" and "400:1" are different claims.
- **Structured fields must be evidence-contained** — a `quantity` must
  appear in a quote (a number the quote doesn't state is an overclaim);
  `material` / `method` also pass when the quoted passages' full chunk
  text, the grounding chunks, or the cited source's title/abstract state
  them. The violation names where the gate looked.
- **Composites are derivations** — conjunct-of atoms minted first; the
  composite cites atoms, never papers. Cross-binding (a property from
  system B on a phenomenon from system A) is new content: it needs its
  own evidence or mints as a `precis:Hypothesis` (declarative sentence,
  type carries the epistemic status, `testableBy` names the
  discriminating experiment).
- Computed (pathway) evidence: see the next section.
- **Definition-only grounding is not evidence** — an evidence edge
  whose only grounding is a definition refuses mint
  (`definition-only-evidence`). Remedy: attach a sourced or verified
  grounding.
- **One public identifier per passage** — provenance content is the
  source's identifier + quote + snip. A paper is cited by its DOI; an
  `edgar` filing by its SEC accession number (the ref slug; the source
  node is its archive URL, with a `precis:secAccession` literal; no
  `pdf_sha256` needed); a `datasheet` by `urn:sha256:` of its PDF, with
  its fetch URL as `rdfs:seeAlso` when known; a `web` page by
  `urn:sha256:` of the cited snapshot's raw bytes, with the URL as
  `rdfs:seeAlso`. The page's sha is frozen onto
  the passage at approve; it is never read from the payload, and a web
  page with no sha on record (cached before the sha was recorded) is
  refused. Refresh the URL and cite a passage from the new snapshot.
  Drift checks compare the cited snapshot's frozen sha with the current
  version. If it differs, the claim page shows "source changed since
  approval". Signing still proceeds on the frozen quote and sha.
  A source with no ruled identifier — textbook/ISBN, patent — keeps its evidence *edge* (visible
  internally) but its passage stays OUT of the payload until its
  grounding lands.
- **The sha pin is the ref's `pdf_sha256`** (the held file). TWO
  `pdf_sha256` identifiers on a ref is the normal shape (canonical +
  as-downloaded alias) and does NOT block minting. None anywhere =
  unmintable until the PDF is re-hashed or acquired.

## Mint gates — computed (pathway) evidence

- **Computed evidence must still stand** — a `pw` evidence
  edge pins `(pathway_ref_id, content_key)`; mint refuses when the
  pathway was superseded or its content key moved (`computed-stale`),
  when the edge's stated barrier no longer matches the pathway's own
  `graph.links` numbers (`computed-mismatch`), or when the edge pins no
  key at all (`computed-pin`). Remedy: re-attach the superseding
  pathway, or re-state the claim's barrier to match the current graph.
  A hypothesis cites no evidence — a computed edge on a hypothesis hub
  refuses too.
- **A standing computed edge grounds a claim** — a claim whose only
  evidence is a live `pw` edge mints non-hanging. A re-dispatch still
  computing does not block it: the cited numbers are the current
  computed state, at `precis:evidenceTier "computed-provisional"`
  (otherwise `"computed"`). The artifact cites the pathway as
  `urn:precis:pathway:<key>` (sha of its inputs and computed edges).
  Approve freezes the pin set; a later recompute does not change what
  sign publishes. To cite the new numbers, reopen and re-approve.

## Mint gates — quote mechanics

- **Quote mechanics** — the quote must be verbatim and contiguous
  within ONE stored chunk (adjacent sentences in the same chunk may be
  joined; never across chunks). **Span policy: pick the minimal
  single-chunk span that contains every structured field** (material,
  method, quantity, …) — one contiguous passage that states the whole
  claim beats a scatter of lean fragments, because the artifact's public
  reader sees only the quotes. Fall back to multiple tight quotes only
  when no single-chunk span covers all fields. Keep it free of
  citation markers (including markdown-link residue like
  ``[\[1,2\]](#page-…)`` and superscript residue like
  ``…report.<sup>8</sup>`` — even a quote trimmed just before the tag,
  leaving a citing sentence, is hearsay), and any structured `quantity`
  value must appear inside some quote. The citation-marker check is a
  regex, so bracketed chemical nomenclature — "[60]fullerene", "[2+2]
  cycloaddition" — false-positives as a citation; trim or re-pick the
  quote to exclude the bracketed token (quotes stay verbatim — never
  rewrite one to dodge the gate). Scientific superscripts
  (``cm<sup>-1</sup>``, ``Fe<sup>3+</sup>``, ``10<sup>3</sup>``,
  ``<sup>13</sup>C``, ``m<sup>2</sup>``) are exempt by context and do
  not trip it.
- **Snip vs chunk overlap** — consecutive chunks overlap at their
  boundary, so a snip drawn from an overlap region matches 2× and is
  refused. Remedy: extend the quote one sentence into text unique to
  its chunk and snip there — never weaken the snip.

## Mint gates — grounding and style

Grounding reaches the prefill through **both** edge shapes: inbound
evidence edges carry per-edge grounding-chunk pointers; outbound
`derived-from` links ground through their `dst_chunk_id` pin. A hub
whose approve form shows no passages is missing both — re-ground it,
don't hand-type a payload.

Style: a quantitative claim corroborates in the **measured quantity**
(e.g. transistor counts for Moore's law), never in marketing labels
("65 nm node" names no physical dimension) — a passage in the wrong
currency imports a unit confusion into the artifact.

Reviewer check at approve/sign: a measurement or mechanism claim needs at
least one grounding passage from the body that describes the measurement
(methods, results or a figure caption) — an abstract or a definition
sentence alone is not enough. Every method, instrument or quantity the
sentence names (TEM, STS, a value) must appear in some grounding passage,
matching acronym and expansion both ways as the paper writes them. The
preflight list warns (`term-coverage`, never blocking) on any method, acronym or number the
claim names that no grounding passage carries, and name up to three chunks
of the hub's papers that do, figure captions and methods first. Sign
refuses when evidence was attached after the grounding froze (gate
`grounding-stale`); the newer evidence needs a human re-review before
approval. A row approved before 2026-10-04 has no recorded freeze time; its
last state change stands in, so evidence linked before that change is not
listed — compare the hub's evidence against the grounding by hand.

## Claim-sentence grammar — moved to its own skill

The approved title's shape — mandatory epistemic mode, the controlled
evidence-verb vocabulary, tense rules (`past-passive` blocking,
`past-tense`/`present-perfect` advisory), self-containment, no author
names, numbers matching the source in value and bound, notation per
[[precis-notation-canon]] with quote-containment winning — is in
[[precis-nanopub-claim-grammar-help]]. Write to it at authoring; approve
verifies conformance and does not compose the sentence.

## Publish-time gates (past mint — why a signed claim may not publish)

Distinct from mint gates; enumerated on
the `/claim/fi<id>` page's review section — one page, reader
evidence + review-and-sign (`/nanopub/fi<id>` is the workbench deep
link framing it):

- **Withheld evidence edges** — evidence edges are **born withheld**:
  an edge neither verified nor human-signed-off blocks publication;
  there is no mute button. `meta.support` is a *verdict*, stamped only
  by something that read the pinned passage and only with its
  `support_reason` + `verified_by` (plus `verified_at`,
  `verified_claim_sha`) — never a mint-time default. Editing the claim
  sentence invalidates sha-carrying verdicts, so an edited hub's edges
  re-enter verification rather than keeping a stale stamp. A no is
  memoed on the edge (`rejected_claim_sha`), so re-verification skips it
  until the claim is edited: remove or sign off such an edge on the claim
  page. The literal sign-off stays human-only.
- **Trust allowlist** — only pinned (identity, key-fingerprint) pairs
  are trusted, and publishing requires the *attesting* (human) entry.
- **Order** — atoms publish before the composites citing them; hanging
  claims never publish; a drifted or disputed hub is blocked.

## Content review is a separate axis from gate admissibility

Every gate above (mint and publish) checks *form* — well-formed,
sourced, traceable. Whether anything else in the corpus actually
**disagrees** with the claim is a different question, and two relations
carry that signal, split along who has decided:

- **`disputes`** — free to file (agent, human, or an LLM judge), **never
  blocks**, from any source kind or direction. "These two claims appear
  to conflict; someone should look." File one whenever you spot a
  possible conflict — a duplicate, a scope mismatch, a unit error, a
  genuine contradiction — via `create {"path": "finding/link", "id": "fi<id>", "target": "fi<other>", "rel": "disputes"}` between the
  two claim-hub findings. It renders as a visible, non-red "open
  question" on the claim page and in the overview's
  `open_disputes_count` — a question, not a demerit against either hub.
- **`contradicts`** — adjudication-only. **Blocks the mint mechanically**,
  and unconditionally: any live `contradicts` edge touching the hub, either
  direction, any counterpart ref kind, blocks. No tool mints a
  `contradicts` edge, so a live claim-graph `contradicts` row should be rare
  and always traceable to an adjudication decision.

**When in doubt, file `disputes`.** It is the free, always-available,
never-wrong move for "I think these disagree" — it can never mis-block
a claim, and a suspected conflict you can't confidently classify (is
this the same system? same conditions? a real contradiction or a units
slip?) is exactly what it exists for. Never file `contradicts` by
hand — it only ever derives from adjudication; filing one yourself is
against the contract regardless of what any one write door happens to
check.

## Triage a gate refusal (small-model-safe: classify and file, never fix)

Gate refusals are machine-precise; classifying them needs no judgment.
For an unminted hub, read the review page / preflight refusals and file
per class — do not mutate the hub, its edges, or its sources:

- `[grounding] no DOI` + the source HAS one (check the publisher) →
  propose the `meta.doi` backfill to a human.
- `[grounding] no DOI` + genuinely DOI-less (book, patent) → note the
  edge-stays/passage-out policy on the hub; nothing to fix.
- `[grounding] … has no DOI on record` → the passage names a DOI the
  source ref does not carry. Approve cites only the ref's own DOI (it
  overwrites a typed-in one), so backfill the ref's DOI first, then
  re-approve.
- `[grounding] datasheet has no single pdf_sha256` → the datasheet's
  PDF identity is missing or ambiguous; a re-ingest/sha-hygiene item for
  a human, not a payload fix.
- `[grounding] web page has no content_sha256 on record` → the page was
  cached before the sha was recorded; `get {"path": "web/get", "id": "<url>", "mode": "refresh"}` fetches a snapshot with the sha. Pick the passage's
  chunk_id from the new snapshot before re-approving.
- `[grounding] edgar source has no parseable SEC accession` → the ref's
  slug is not a dashed accession; a re-ingest/slug-repair item for a
  human, not a hub fix.
- `[pdf-sha] 0 rows` → acquisition/backfill item.
- `[pdf-sha] >1 rows` → only ambiguous when the ref's `pdf_sha256` is
  unset; file that combination, otherwise it's the benign alias pair.
- `[primary-source]` (hearsay section or in-quote citation marker) →
  hunt-the-primary todo naming the cited work; the claim stays hanging.
- `[report-attribution]` / `[report-genre]` / `[definition-copula]` →
  the sentence lacks the named shape; a human rewords it in the approve
  form. If the sentence is really an empirical result, the type is wrong:
  approve it as a claim (name the method), never loosen the check.
- `[report-source-genre]` → the report is grounded in a journal article.
  File it: either the real reporting document (proceedings, company
  report, filing) must be acquired and re-grounded, or the sentence is a
  claim.
- `[quote-verbatim]` / `[snip]` → the payload needs a human re-trim;
  point at the chunk, don't rewrite the quote yourself.

Quote-trimming, claim restructuring (atom vs composite), and every
approve/sign/signoff click stay out of scope for this triage.

## Editing claim wording and scope

Before signing (candidate/reviewed), edit the claim in place with
`create {"path": "finding/edit", "id": "fi<N>", "title": "..."}` or `meta={'scope': {...}}`.
Hypotheses also accept `testable_by='...'` / `motivation='...'` with prior
prose retained in metadata history.
No version row is created. A changed claim returns its unsigned review row to
candidate and lists every direct graph user flagged for re-review: drafts,
linked findings/claims, pathways, quests and todos. Draft approval watermarks
are revoked; each affected ref stores `meta.claim_review_required['fi<N>']`
with the UTC change time and reason (numeric kinds: `view='raw'`; drafts:
`view='review'` lists notices while review is pending). Chunk-addressed users
currently cause title/scope edits to refuse atomically until reference
retargeting is supported.
No-op and scope dry-run edits leave review state unchanged.

For signed or anchored claims, use the re-review or successor operation above
before editing the wording. A successor must be signed with the predecessor's
key.

## Publish states

`get {"path": "finding/get", "id": "fi123", "view": "publish-preflight"}` reads the
publish-time gates from stored records, without network calls or state
changes. It reports **clear to publish** when no blocking issue remains,
otherwise one line per issue marked **blocking** or **note**. Notes do not
block publication. This complements `view='mint-preflight'`, which checks
the candidate payload before approval.

For `grounding-stale`, reopen the claim to candidate
and ask for approval of its grounding. A signer who has read the newer
evidence edges can use the claim page's accept-newer-evidence checkbox.

`anchored` → `publishing` → `published`. While a row is `publishing` (the
registry upload is in flight), supersede, reopen, restage and a second
publish all refuse it. A row that stays `publishing` after an ambiguous
registry response is resolved without you by the publication operator:
present becomes published, absent goes back to anchored. Re-read later.
For withheld evidence edges, ask the evidence-verification operator to
re-verify them, or a person to sign off after reading the passages.

## OpenTimestamps (OTS) anchoring

Signed artifacts are anchored to Bitcoin in a daily batch via
OpenTimestamps; a signed artifact counts as `anchored` once its batch is
stamped. An anchor proves existence **no later than** T — an upper bound
only, nothing about authorship — and exists for key-rotation scoping, so
granularity caps at one batch per day. Only a 32-byte content-blind digest
leaves the system. A batch whose proof stays pending for days raises the `nanopub_ots` alert
`stuck-pending:{batch_id}` (warn). Ask the timestamp operator to inspect
and re-stamp a stuck timestamp batch; there is no agent repair call.
Stored bytes that fail the integrity
audit raise a critical `audit-mismatch` alert. An external nanopub that
asserts one of our AIDA sentences raises a `concurrence` alert.
