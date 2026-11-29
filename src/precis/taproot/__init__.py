"""Taproot — the evidence-grounded claim graph.

Seniority and citation selection exclude explicit setup mismatches
(``support.setup_mismatch``). Missing comparisons stay unknown.
Evidence rendering retains every passage pointer. The bibliography
follows verified preprint publication links for hub citations and pins,
while evidence anchors still reach the held preprint.

A claim lives on one **claim hub**: a ``finding`` tagged ``TAPROOT:claim`` +
``STATUS:canonical`` (off the ``chase`` STATUS lifecycle, so a re-picked
finding is never mistaken for a hub). Papers attach as evidence edges. An
overlay on ``finding``/``ref_tags``/``links`` — own schema is
``claim_embeddings`` (migration 0101) plus link relations ``establishes``
(0094, no inverse — hubs read evidence via ``links_for(direction='in')``),
``refines`` (0100), ``conjunct-of`` (0126, atom -> composite, asymmetric, no
inverse), ``motivated-by`` (0135, hypothesis -> the provoking artifact, same
no-evidence-flow contract), ``disputes`` (0151, hub<->hub or paper->hub —
"appears to conflict", free to file, never blocks, no evidence flow;
``docs/backlog/disputes-edge-nonblocking-disagreement.md``),
``explains`` (0203, explaining claim hub -> explained claim hub — the "X
because Y" causal split of a composite; directed, acyclic, advisory, never
feeds ``derive_evidence``/trust/the cite fallback);
``corroborates``/``contradicts`` reuse existing slugs, endpoint kinds
disambiguate — ``contradicts`` is adjudication-derived only (Part 2 of
that same item, not built) and not itself fileable through
:func:`.hub.link_claims`. A hub is **atomic** (evidence-bearing),
**composite** (an un-decomposable bundling sentence, no direct evidence —
:mod:`.hub`), or **hypothesis** (evidence-free by type — carries motivation +
a discriminating experiment instead, ``refs.meta.artifact_type``, minted via
``handlers/_finding_hypothesis.py``; the widening pass excludes hypotheses,
:func:`.canon.not_hypothesis_predicate_sql`, so it never becomes a
confirmation engine for its own guess). Orthogonal to that artifact axis is
the **claim type** (:mod:`.claim_type`, ``refs.meta.claim_type``). Calculations
share measurement policy and retain method and model in scope. Landscape
hubs dedup by sentence, skip widening and disputes, use consensus
verification, and cannot be published. Design: `me694691`;
governance: taproot evidence relations (+ the living citation pins).

Unsigned claim title/scope and hypothesis-prose edits keep the hub identity
and reopen unsigned approval in place. ``consumer_review`` invalidates draft
review watermarks and records a review-ledger proposal plus timestamped
per-source metadata on every live graph consumer; the edit acknowledgement
lists them. It shares the claim transaction and ordered ref locks, so edits
never half-apply and reciprocal consumer updates never deadlock. Signing is the
freeze boundary: a historical signed artifact on a reopened row still requires
supersession, internal edits mint no versions, and artifact/proof bytes stay
untouched (signed reopen/demotion alignment: the nanopub supersede slice).

:mod:`precis.handlers.finding` owns the underlying ref kind. Taproot owns
the claim graph. :mod:`precis.nanopub` signs approved hubs.

Extraction starts with a measured 1536-token budget and retries a truncated
reply once at 3072. Provider ``length``/``max_tokens`` stops override even
parseable JSON: the router can recover an inner atom from an incomplete
payload. Structural checks cover transports without stop metadata. Repeated
truncation raises in strict callers and returns empty in lenient callers;
route-log features retain the provider stop, ``truncated`` and ``max_tokens``.

**Lifecycle — ten stages**, extract -> admit -> place -> ground -> widen ->
weigh -> oppose -> adjudicate -> gate -> publish:

| # | Stage | Status | Where |
|---|---|---|---|
| 1 | Extract — is this sentence a claim? | live | :mod:`.canon` |
| 2 | Admit — falsifiable/self-contained/method-attributed/single | live; advisory at mint, blocking at approve | ``nanopub/gates.py::_BLOCKING_LINT_CODES`` |
| 3 | Place — same claim already held? | live | ``place`` |
| 4 | Ground — which passage supports it | live, per-passage | |
| 5 | Widen — who else in the corpus speaks to this? | built, dark | ``workers/hub_refine.py`` |
| 6 | Weigh — how much independent support? | display-only, gates nothing | ``handlers/_finding_evidence.py`` union-find count |
| 7 | Oppose — what conflicts? | live on both judge paths: files a non-blocking ``disputes`` link rather than dropping the old edge (docs/backlog/disputes-edge-nonblocking-disagreement.md D3) | ``workers/_chase_llm.py::_verify_support_with_caveats`` -> ``hub_refine._attach_disputes`` |
| 8 | Adjudicate — is the conflict real, who wins? | **absent** | |
| 9 | Gate — publishable? | live, admissibility only | |
| 10 | Publish | :mod:`precis.nanopub`'s layer entirely | |

Two structural cautions. **The ratchet**: every stage promotes; nothing
demoted until a new ``disputes`` filing (Part 1) or an adjudicated
``contradicts`` edge (Part 2, not built) triggers
:mod:`precis.nanopub.demote` (state rules owned there) or
``chase_trigger``'s ``TAPROOT_DUE`` re-open
marking (dark) — both re-open, neither adjudicates (stage 8 is still
absent, so a re-opened claim stays unblessed). **Scale changes the risk of
a wrong judge**: at ~1.5k hubs a
bad-verdict rate that is a nuisance by hand is corpus-wide, and a
demoter wired to a bad judge can un-approve as fast as a good one approves —
every automated writer here needs a confidence floor, an idempotency story,
and a dry-run mode before its first large run.

**Support is a verdict, never a default.** ``links.meta.support`` is written
only together with ``support_reason`` + ``verified_by`` (+ ``verified_at``,
``verified_claim_sha`` — the hub's ``claim_sha`` at verify time); an attach
path with no verdict omits the key, so a new edge is **born withheld**
(``nanopub.preflight.withheld_edges``) until a verifier certifies it
(``hub_refine``'s re-verify arm, or ``precis taproot verify-edges``).
``verified_claim_sha`` makes invalidation forward-only: editing a claim's
wording withholds its old verdicts on sha mismatch, but a pre-sha legacy
stamp stays valid until the operational re-verify pass rewrites it.

**Every mint door runs the canonicalizer.** The agent's
``put(kind='finding', supporters=…)`` (``handlers/_finding_hub_mint.py``)
runs the same ``block -> dedup_judge -> place`` cascade as backfill,
directed mint and the chase bridge before it mints: ``attach`` lands the
evidence on the matched hub (response: *converged onto fi<id>*),
``new_contradicts`` writes the ``disputes`` link, and ``needs_review``
**mints anyway** and files a review todo naming both hubs — a hand-authored,
grounded claim is never dropped, unlike the automated callers which get a
re-run. ``dedup=False`` is the explicit escape and says so in the response.
The ``pub_id`` content hash is not the dedup: identical wording twice is
rare; its only job is the concurrent-identical-sentence race in
``hub.mint_hub``. It no longer appears in agent-facing output — hubs are
addressed as ``fi<id>``; the signed artifact carries the sentence hash.
``get(view='similar')`` and the web review page's "Nearest claims" panel
(``precis_web/nanopub_render.py``, with the guarded merge door) expose the
same neighbourhood to agent and approving human alike.

The judge requires overlapping conditions and comparable methods for a
contradiction. This prevents automatic ``disputes`` edges between compatible
claims, such as opposite trends in adjacent pressure regimes.

Module map (detail lives in each module's own docstring):

- :mod:`.canon` — the canonicalizer cascade: ``extract_claim`` -> ``block``
  -> ``dedup_judge`` -> ``place``; verdict ``Placement.action`` in
  ``attach``/``new``/``new_contradicts``/``needs_review``. Invariant:
  over-merge (false ``same``) is the one dangerous direction, gated to zero
  by :mod:`.eval_canon`; under-merge is tolerated.
- :mod:`.hub` — the single write door: ``mint_hub``/``attach_evidence``/
  ``apply_placement``/``link_claims``/``apply_extraction``/``merge_hubs``.
- :mod:`.seniority` — pure read/derive, never stored: supporters split into
  ``establishes`` originators vs corroborators by walking ``cites`` among
  the supporter set on read; also derives ``refines``/``conjunct-of``.
- :mod:`.cite` — the cite-key policy for ``precis resolve`` and draft
  export: derived originators, falling back to corroborators then
  in-flight, recomputed every run.
- :mod:`.trust` — read-time trust ladder for a finding-backed citation:
  ``clean`` < ``abstract`` < ``vouched`` < ``unverified`` < ``unsupported``.
- :mod:`.resolve` — inline ``[N]`` marker -> ``doi``/``s2_id``/``held_ref_id``
  via ``chunk_citations`` (the ``bib_mark`` sweep's output).
- :mod:`.authoring` / :mod:`.backfill` / :mod:`.lookup` — cite-seeded hub
  mint, legacy ``[pc]``/``[pa]`` draft-cite conversion, and read-only
  "what hubs does this paper ground".
- :mod:`.migrate` — the composite->atomic migration runner (``precis taproot
  migrate``): dry-run extraction with gated verdicts, JSONL persistence for
  A/B runs; writes nothing (apply not built).
- :mod:`.reground` / :mod:`.repair_evidence` — "no source, no atom": rank a
  source's body chunks against a claim, verify by LLM, then post-validate
  the quote in code (verbatim, unique in the paper).
- :mod:`.notation` — notation-canon linter and authored-text masker (preserves DOI titles).
- :mod:`.repair_cites` — repairs dangling draft cites via recorded successors.
  Finding locks precede draft locks so retirement can rewrite shared drafts.
- :mod:`.directed` — demand-driven claim minting (``precis taproot
  direct-mint``, dry-run default): one-way fit claim->evidence, then the
  same block->judge->place cascade.
- :mod:`.grounding` — the "is this chunk evidence-grounding-eligible"
  predicate, shared (not duplicated) by backfill, reground, chase, repair.

Producers (dark by default; no-op with no embedder): the forward chase bridge,
``hub_refine`` (stage 5, grown into reground), ``chase_trigger``,
``inbound_ground`` (a freshly embedded paper verified against its nearest
hubs — evidence with no citation path) and the TAPROOT axis classifier, with
their enablement rules — owned by the ``precis.workers.hub_refine`` module
docstring.

Authoring doors (all through :mod:`.hub`): ``put(kind='finding',
supporters=[…])`` / ``precis taproot mint`` (:mod:`.authoring`);
``link(kind='finding', id='fi<hub>', rel=…)`` onto an existing hub;
``rel='refines'``/``rel='disputes'`` mint claim->claim links (advisory,
no evidence flow — ``disputes`` never blocks, free to file by anyone);
``precis taproot backfill`` / the ``taproot_backfill`` job (:mod:`.backfill`,
runs on the cluster worker, never in the MCP handler);
``put(kind='finding', mode='directed_mint')`` previews :mod:`.directed`
qualification and placement (``apply=True`` re-qualifies, then writes).
Title edits save writer attribution inside the claim's identity-change
transaction so a failed edit leaves provenance intact.

Read surfaces: ``get(kind='finding', view='evidence')`` (originators/
corroborators/contradicts tables); the default ``finding`` search cohort
unions hubs alongside ``STATUS:established``; the ``/claim/<head>`` page;
the fisheye Claims ring.

Not built: citation-card dedup, the S2 global-citation-count originator
fallback, the integrity axis, a corpus-wide backfill sweep, ``refines``
evidence-flow. Skills:
``precis-taproot-help`` (orientation, citing), ``precis-taproot-mint-help``
(authoring/minting/merging), ``precis-taproot-backfill-help`` (batch
``[pc]``/``[pa]`` conversion).
"""

from __future__ import annotations
