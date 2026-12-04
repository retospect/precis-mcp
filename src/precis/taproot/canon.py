"""Taproot Phase 1 — flat claim canonicalization (the gate).

Design: `me694691` §"The crux — canonicalization = flat
claim dedup". Acceptance bar: the fixture eval scores **zero over-merges**
(``tests/test_taproot_eval_canon.py``). Four functions, one cascade:

1. :func:`extract_claim` (SMALL) — a chunk -> :class:`ClaimExtraction`:
   zero or more AIDA-atomic claims, an optional ``composite`` bundling
   sentence, and rejected conjuncts (:class:`NotClaim`); NO-CLAIM is an
   *empty* extraction, never ``None``. :func:`extract_claim_strict_big` is
   the same contract at BIG tier (selective escalation, not a blanket
   bump).
2. :func:`block` — no model; ANN over ``TAPROOT:claim`` hub
   ``finding_body`` embeddings -> the ``k`` nearest :class:`MergeCandidate`
   hubs.
3. the :data:`DEDUP_MAX_DISTANCE` cost cutoff — under the ``embedding``
   decide mode (the ``claim.dedup`` default) a *measured* ANN distance
   beyond it is ``different`` on the embedding alone, no judge call
   (:func:`judge_candidate`); unmeasured candidates
   (``MergeCandidate.measured`` False — same-passage, unembedded or
   campaign-lexical recall) always reach the judge.
4. :func:`dedup_judge` (MEDIUM) — THE crux call: ``same``/``different``/
   ``contradicts``, one bounded pairwise judgment, **biased hard toward
   "different"** (over-merge is the dangerous error, under-merge is
   recoverable).
5. :func:`place` — deterministic branching; a low-confidence ``same`` is
   re-checked by :func:`merge_confirm` (BIG); still-unconfirmed ->
   ``needs_review``, never auto-applied.

Every model call routes through :mod:`precis.utils.llm.router`. Phase 1
persists nothing — no migration, no hub/edge writes.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from precis.embedder import EmbedderUnavailable
from precis.errors import BadInput, Upstream
from precis.store._chunks_ops import _prepare_filtered_ann
from precis.utils.llm import decide
from precis.utils.llm.router import LlmRequest, LlmResult, Tier, route

if TYPE_CHECKING:
    from datetime import datetime

    from precis.store.store import Store

log = logging.getLogger(__name__)

# ── the closed TAPROOT namespace ────────────────────────────────────────────
#
# Registered here (mirrors ROLE3, ``workers/classify.py``). The axis
# classifier that writes these tags is built (``data/axes/taproot.yaml`` via
# ``workers/axis_pass.py``); `block` reads it, and on an untagged corpus it
# finds no tagged hubs and returns empty (brand-new claim) — the correct
# degrade.
TAPROOT_NAMESPACE = "TAPROOT"
TAPROOT_CLAIM = "claim"
TAPROOT_REVIEW = "review"

#: ``STATUS:canonical`` — the second half of the claim-hub definition (see
#: :func:`claim_hub_predicate_sql`). Homed here, next to
#: :data:`TAPROOT_NAMESPACE`/:data:`TAPROOT_CLAIM`, rather than in
#: :mod:`precis.taproot.hub` (the module that actually writes it, via
#: :func:`~precis.taproot.hub.mint_hub`) — ``hub.py`` already imports
#: :data:`TAPROOT_NAMESPACE`/:data:`TAPROOT_CLAIM` from this module, so a
#: home in ``hub.py`` would make this module import back from its own
#: importer. ``hub.py`` imports these back from here instead.
STATUS_NAMESPACE = "STATUS"
STATUS_CANONICAL = "canonical"

#: Bind params for :func:`claim_hub_predicate_sql`'s ``%(name)s``
#: placeholders — merge into a query's own params dict.
CLAIM_HUB_PREDICATE_PARAMS: dict[str, str] = {
    "taproot_ns": TAPROOT_NAMESPACE,
    "taproot_claim": TAPROOT_CLAIM,
    "status_ns": STATUS_NAMESPACE,
    "status_canonical": STATUS_CANONICAL,
}


def claim_hub_predicate_sql(*, ref_alias: str = "r") -> str:
    """The claim-hub definition, as a pair of ``AND``-ed ``EXISTS`` SQL
    clauses over ``ref_alias.ref_id`` (default ``r``).

    :func:`~precis.taproot.hub.mint_hub` writes **both** ``TAPROOT:claim``
    and ``STATUS:canonical`` atomically, and is the only writer of
    ``STATUS:canonical`` anywhere. ``TAPROOT:claim`` alone (no
    ``STATUS:canonical``) is a chase-tree finding mid-lifecycle
    (``STATUS:established``/``dead_chain``/``multi_candidate``), not a
    hub. This function **is** the definition — every reader needing "is
    this a claim hub" should call it rather than reinvent the predicate
    (three readers once didn't and offered 280 chase findings as hubs,
    ``docs/backlog/claim-hub-definition-divergence.md``).

    ``EXISTS`` rather than join-and-filter: a hub can carry at most one
    live tag per (namespace, value), but ``EXISTS`` can't multiply the
    outer row count even if that were ever violated, where a ``JOIN``
    silently could.

    Deliberately no ``rt.expires_at`` filter — mirrors :func:`block`, the
    hot dedup path this predicate was extracted from.
    ``workers/health_digest.py::_check_claim_hub_dedup_index`` does filter
    it but can't import this helper (that module asserts zero ``llm``
    imports; this module imports :mod:`precis.utils.llm.router`), so it
    keeps its own literal copy instead.
    """
    return f"""\
    EXISTS (
        SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = {ref_alias}.ref_id
           AND t.namespace = %(taproot_ns)s AND t.value = %(taproot_claim)s
    )
    AND EXISTS (
        SELECT 1 FROM ref_tags rt JOIN tags t USING (tag_id)
         WHERE rt.ref_id = {ref_alias}.ref_id
           AND t.namespace = %(status_ns)s AND t.value = %(status_canonical)s
    )"""


def not_hypothesis_predicate_sql(*, ref_alias: str = "r") -> str:
    """The "this hub asserts a finding, not a conjecture" clause — AND it
    onto :func:`claim_hub_predicate_sql` in any pass that *acts on* a claim.

    A hypothesis hub carries ``TAPROOT:claim`` + ``STATUS:canonical`` like
    any other (:func:`~precis.taproot.hub.mint_hub` writes both
    unconditionally), so the claim-hub predicate alone can't tell the two
    apart — for *reading* the corpus a hypothesis is a claim hub. It
    matters for passes that go looking for supporting evidence: widening a
    conjecture (``hub_refine``) is a confirmation engine
    (`me691969`) — it manufactures the
    evidence a hypothesis's own gates refuse it.

    Reads ``refs.meta->>'artifact_type'``
    (``handlers/_finding_hypothesis.py::META_ARTIFACT_TYPE``), not the
    ``hypothesis-proposed`` tag (dropped once a human triages) or
    ``nanopub_publish.artifact_type`` (exists only after approve) — a
    hypothesis is one from the moment it's minted.
    """
    return (
        f"({ref_alias}.meta->>'artifact_type') IS DISTINCT FROM %(hypothesis_artifact)s"
    )


#: Bind param for :func:`not_hypothesis_predicate_sql`.
NOT_HYPOTHESIS_PREDICATE_PARAMS: dict[str, str] = {
    "hypothesis_artifact": "hypothesis",
}


#: The two non-empirical artifact types (``report``, ``definition``;
#: ``nanopub/gates.py``). Set only at approve, written to
#: ``refs.meta.artifact_type`` so a cohort query can see the type before or
#: without a publish row (the same durable-marker shape as ``hypothesis``).
NONEMPIRICAL_ARTIFACT_TYPES: tuple[str, ...] = ("report", "definition")


def not_nonempirical_predicate_sql(*, ref_alias: str = "r") -> str:
    """The "this hub's sentence is judged as an empirical claim" clause —
    AND it onto a pass that *rewrites* a claim sentence into the empirical
    shape (the reword sweep). A ``report``/``definition`` hub is exempt
    from the epistemic pair by type and answers to replacement checks
    instead; rewording one to "name the method that showed this" would
    move it out of its type or manufacture a method it never had.
    Separate from :func:`not_hypothesis_predicate_sql` on purpose: the
    evidence-widening passes (``hub_refine``/``chase_trigger``) have no
    quarrel with a report or a definition, only the rewrite does."""
    return (
        f"NOT COALESCE(({ref_alias}.meta->>'artifact_type') "
        "= ANY(%(nonempirical_artifacts)s), FALSE)"
    )


#: Bind param for :func:`not_nonempirical_predicate_sql`.
NOT_NONEMPIRICAL_PREDICATE_PARAMS: dict[str, list[str]] = {
    "nonempirical_artifacts": list(NONEMPIRICAL_ARTIFACT_TYPES),
}


def claim_sha(title: str) -> str:
    """Stable content hash of a claim sentence (a hub's ``title``).

    Shared between ``workers/chase_trigger.py`` (which stores it per
    ``claim_embeddings`` row so a claim edit invalidates the stale vector)
    and ``workers/hub_refine.py`` (which stamps it onto
    ``finding.meta['last_refined_sha']`` at refine time and reopens a hub
    whose title has since changed) — both must agree on the hash or the
    two passes silently disagree about what "changed" means. Mirrors
    ``classify_topics.topic_marker_value``'s blake2b idiom.
    """
    return hashlib.blake2b(title.strip().encode("utf-8"), digest_size=8).hexdigest()


Verdict3 = Literal["same", "different", "contradicts"]

#: :func:`dedup_judge` / :func:`merge_confirm` confidence below this on a
#: "same" verdict is not trusted directly — :func:`place` re-checks it via
#: :func:`merge_confirm` (dedup_judge) or treats it as unconfirmed
#: (merge_confirm itself) before ever attaching. Picked conservatively (the
#: over-merge guard is the whole point of Phase 1); tune against the fixture
#: once the live eval (``eval_canon.py``) is run.
MERGE_CONFIDENCE_THRESHOLD = 0.85


class Verdict(TypedDict):
    """One ``dedup_judge`` / ``merge_confirm`` outcome."""

    #: ``"error"`` only from :func:`dedup_judge` on a dispatch failure —
    #: not a verdict; :func:`judge_candidates` retries it once and
    #: :func:`place` refuses to mint while one is left.
    verdict: Verdict3 | Literal["error"]
    confidence: float
    rationale: str
    #: ``"<rung transport>:<model>"`` — the chain rung that judged the
    #: verdict, stamped by :func:`dedup_judge` off the dispatch result
    #: (``LlmResult.rung_transport``/``model``), so a dedup decision can be
    #: audited back to the wire that produced it (gr639347 — the judge's
    #: quota fallback can land the call on a different rung than rung 0).
    #: Unset on ``"error"`` verdicts (nothing judged) and on
    #: :func:`merge_confirm` outcomes.
    judge: NotRequired[str]


@dataclass(frozen=True)
class CanonicalClaim:
    """A claim normalized to a sentence + a light scope note.

    ``scope`` is deliberately loose — a handful of optional string keys
    (``material`` / ``method`` / ``quantity`` / ``regime``), not an
    ontology (taproot.md §Non-goals #5). May be ``{}``.
    """

    sentence: str
    scope: dict[str, str]
    #: The extractor's sort of the claim, a member of :data:`CLAIM_TYPES`
    #: or ``None`` (unsorted — legacy payloads, out-of-set answers).
    #: Persisted by :func:`~precis.taproot.hub.mint_hub` as
    #: ``refs.meta.claim_type``; the per-type behaviour table lives in
    #: :mod:`precis.taproot.claim_type`. Never part of the identity key.
    claim_type: str | None = None


#: The closed claim-sort set (`me690796`).
#: Defined here, not in :mod:`precis.taproot.claim_type`, because the
#: extractor prompt below embeds the definitions and ``claim_type`` imports
#: this module. The strings are stored verbatim in ``refs.meta.claim_type``.
CLAIM_TYPES: tuple[str, ...] = (
    "measurement",
    "calculation",
    "definition",
    "capability",
    "mechanism",
    "landscape",
)
CLAIM_TYPE_CHOICES = "|".join(CLAIM_TYPES)

#: Definitions shared verbatim by :data:`_EXTRACT_PROMPT` (mint path) and
#: ``claim_type._PROMPT_CLASSIFY`` (backfill), so both sort the same way.
CLAIM_TYPE_DEFINITIONS = """\
type = the sort of claim, exactly one of:
  measurement — an experimentally measured quantity, trend, or observed
    result ("…a work function of 4.9 eV measured by photoemission").
  calculation — a result or prediction obtained from a calculation,
    simulation, or theoretical model ("…DFT with PBE predicts an adsorption
    energy of −0.74 eV"; "…NEGF yields a current of 5 μA at 0.1 V").
    Classify by how the result was obtained, even when the same quantity
    can be measured experimentally. A value derived from experimental
    observations (e.g. a fit to measured data) is still a measurement
    when the claim reports the experimental result.
  definition — what a term, structure, or class is: identity, composition,
    classification ("A carbon nanobud is a fullerene covalently bonded to
    the sidewall of a nanotube").
  capability — what a method, material, or device can do, with its
    conditions ("Graphene–fullerene composites can be formed by physical
    mixing").
  mechanism — why or how an effect arises; a causal explanation ("Charge
    transfer from the fullerene cage depletes the tube's conduction band").
  landscape — a background statement of the common case for a whole class
    of systems, the kind a review states and no single experiment confirms
    or refutes ("The properties of carbon nanomaterials are conventionally
    tuned by doping"; "X is widely used to…"). Not tied to one study's
    result."""


def coerce_claim_type(raw: Any) -> str | None:
    """A returned/stored value → a member of :data:`CLAIM_TYPES`, else
    ``None``. Never raises: an unknown sort is "unsorted", not an error."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    return value if value in CLAIM_TYPES else None


class NotClaim(TypedDict):
    """One conjunct :func:`extract_claim` rejected rather than atomized —
    forward-looking, vague, or a comparative with no comparator (the
    carbon-nanomaterials worked example in
    ``docs/backlog/taproot-atomic-claims.md``). Step 8's memo payload: these
    get folded into the surviving composite hub's meta, never minted as a
    hub nobody can ever ground."""

    text: str  # the rejected conjunct, verbatim-normalized
    reason: str  # why it can't be grounded ("forward-looking", "vague", ...)


#: Sentinel :attr:`ClaimExtraction.explains` entry for a pair the model
#: emitted but the parser could not read (wrong shape, non-integer, an index
#: naming no parsed claim). Always out of range, so the migration gate's
#: "indices valid" check rejects it.
BAD_EXPLAINS_PAIR: tuple[int, int] = (-1, -1)


@dataclass(frozen=True)
class ClaimExtraction:
    """The full result of :func:`extract_claim` on one chunk.

    * ``atoms`` — each AIDA-atomic (one subject-predicate fact), evidence-
      bearing. Empty on NO-CLAIM.
    * ``composite`` — the surviving bundling sentence, or ``None``. Kept
      only when decomposition genuinely split something (see
      :func:`_coerce_extraction`) — an already-atomic claim has no
      composite and mints no ``conjunct-of`` links.
    * ``not_claims`` — rejected conjuncts, kept for the composite hub's
      audit memo (step 8), never minted.
    * ``composite_source`` — provenance of ``composite``: ``"model"`` (the
      extraction LLM wrote it), ``"coerced"`` (:func:`_coerce_extraction`
      synthesized it from the source sentence), or ``None`` (no composite).
      Persisted as ``meta.composite_source`` on a minted composite hub.
    * ``explains`` — ``(explaining atom index, explained atom index)``
      pairs into ``atoms`` ("X because Y" -> ``(index of Y, index of X)``);
      each becomes an ``explains`` claim→claim edge Y -> X when applied
      (migration 0203). Advisory structure only — never evidence flow.
      A malformed pair the model emitted is kept as :data:`BAD_EXPLAINS_PAIR`
      so :func:`precis.taproot.migrate.classify_extraction` holds the
      extraction (``bad-explains``) instead of the parser crashing or
      silently dropping it.

    Construct via :func:`extract_claim`, not directly — the three-way
    invariant between ``atoms``/``composite``/``not_claims`` is enforced at
    parse time by :func:`_coerce_extraction`, mirroring :func:`_coerce_verdict`'s
    bias-safe degrade philosophy (fail toward the smaller, safer claim set,
    never mint a bad or degenerate hub).
    """

    atoms: tuple[CanonicalClaim, ...]
    composite: CanonicalClaim | None
    not_claims: tuple[NotClaim, ...]
    composite_source: str | None = None
    explains: tuple[tuple[int, int], ...] = ()

    @property
    def is_empty(self) -> bool:
        """NO-CLAIM: nothing groundable survived (today's ``None``)."""
        return not self.atoms and self.composite is None


#: The NO-CLAIM outcome — dispatch error, empty input, or unparseable/
#: all-rejected model output. A single frozen instance (all fields are
#: immutable) so every degrade path returns the identical sentinel.
_EMPTY_EXTRACTION = ClaimExtraction(atoms=(), composite=None, not_claims=())


def _coerce_extraction(
    atoms: list[CanonicalClaim],
    composite: CanonicalClaim | None,
    not_claims: list[NotClaim],
    source_sentence: str = "",
    explains: tuple[tuple[int, int], ...] = (),
) -> ClaimExtraction:
    """Enforce the atoms/composite/not_claims invariants on parsed model
    output — the ``ClaimExtraction`` analogue of :func:`_coerce_verdict`.
    ``explains`` rides along unchanged (pair validity is the migration gate's
    job, not this coercion's) except that a NO-CLAIM carries none.

    - Zero atoms -> NO-CLAIM: any composite the model still emitted is
      dropped.
    - A lone atom with nothing rejected -> composite folded away (never
      mint a degenerate 1-conjunct bundle).
    - A composite is kept only when decomposition did something real:
      ``len(atoms) >= 2`` or ``not_claims`` non-empty.
    - Two-plus atoms with **no** composite -> **synthesize** it from
      ``source_sentence`` rather than discard (P1-8,
      ``docs/backlog/taproot-migration-extraction-quality-gates.md``): a
      missing bundling-sentence field is a formatting miss, not evidence
      the split was wrong (fi177585 lost a good 2-atom split this way).
      Only an empty ``source_sentence`` (bias-safe floor) still degrades
      to NO-CLAIM — without a bundle, downstream would silently cite only
      the first atom.

    Records which composite survived in ``ClaimExtraction.composite_source``:
    ``"model"`` (model-written), ``"coerced"`` (synthesized above), or
    ``None`` (no composite).
    """
    atoms_t = tuple(atoms)
    not_claims_t = tuple(not_claims)
    composite_source: str | None = None
    if not atoms_t or (len(atoms_t) == 1 and not not_claims_t):
        composite = None
    elif len(atoms_t) >= 2 and composite is None:
        synthesized = source_sentence.strip()
        if synthesized:
            log.info(
                "taproot: extract_claim returned %d atoms with no composite; "
                "synthesizing composite from the source sentence",
                len(atoms_t),
            )
            composite = CanonicalClaim(sentence=synthesized, scope={})
            composite_source = "coerced"
        else:
            log.warning(
                "taproot: extract_claim returned %d atoms with no composite "
                "and no source sentence to synthesize from; degrading to "
                "NO-CLAIM (partial-citation guard)",
                len(atoms_t),
            )
            return _EMPTY_EXTRACTION
    elif composite is not None:
        composite_source = "model"
    return ClaimExtraction(
        atoms=atoms_t,
        composite=composite,
        not_claims=not_claims_t,
        composite_source=composite_source,
        explains=tuple(explains) if atoms_t else (),
    )


@dataclass(frozen=True)
class MergeCandidate:
    """One ANN hit from :func:`block` — an existing claim hub near the
    query claim."""

    hub_ref_id: int
    claim: str
    distance: float
    #: ``False`` when ``distance`` is a placeholder (a same-passage or
    #: unembedded sibling that no ANN query measured): the dedup cutoff must
    #: not read it as "far", so the judge still sees the candidate.
    measured: bool = True


@dataclass(frozen=True)
class Placement:
    """The deterministic outcome of :func:`place`.

    * ``"attach"`` — merge into ``hub_ref_id`` (a confirmed ``same``).
    * ``"new_contradicts"`` — mint a new hub, linked ``disputes`` (a
      non-blocking open question, not the adjudication-only ``contradicts``
      — docs/backlog/disputes-edge-nonblocking-disagreement.md D3) to
      ``contradicts_hub_ref_id``.
    * ``"new"`` — mint a new hub (no matching/contradicting candidate).
    * ``"needs_review"`` — a risky (low-confidence, unconfirmed) merge.
      **Not** auto-applied (taproot.md open #16); the caller should file a
      ``kind='todo'`` rather than attach or silently drop it.
    """

    action: Literal["attach", "new_contradicts", "new", "needs_review"]
    hub_ref_id: int | None = None
    contradicts_hub_ref_id: int | None = None
    reason: str = ""


# ── proxy-grounding gate + per-chunk mint cap (gr204874) ────────────────

_DEFER_VERBS = (
    r"(?:report(?:ed|s)?|show(?:ed|n|s)?|demonstrat(?:ed|es?)|observ(?:ed|es?)"
    r"|found|finds?|describ(?:ed|es?)|propos(?:ed|es?)|suggest(?:ed|s)?"
    r"|review(?:ed|s)?|discuss(?:ed|es)?|achiev(?:ed|es?)|realiz(?:ed|es?)"
    r"|introduc(?:ed|es?)|prepar(?:ed|es?)|synthesi[sz](?:ed|es?))"
)
#: A bracketed numeric citation: ``[12]``, ``[10-15]``, ``[3, 7]``.
_NUM_CITE = r"\[\d+(?:\s*[,\u2013\u2014-]\s*\d+)*\]"

#: Sentence-level shapes that defer to cited work rather than evidence a
#: claim: ``Smith et al. reported ...`` / ``Smith and Jones [4] showed ...``,
#: ``[12] showed ...``, and ``... as reported in [10-15]`` / ``... was shown
#: by [3]`` (attribution to a bracket with nothing else behind it).
_DEFERRAL_RES = (
    re.compile(
        r"^[\W\d]*[A-Z][\w'\u2019-]+(?:\s+(?:and|&)\s+[A-Z][\w'\u2019-]+)?"
        r"(?:\s+et\s+al\.?)?(?:\s*,?\s*"
        + _NUM_CITE
        + r")?,?\s+"
        + _DEFER_VERBS
        + r"\b",
        # Bare surname + verb is too loose ("Doping showed ..."): require
        # either "et al." or a citation bracket right after the name.
        re.UNICODE,
    ),
    re.compile(r"^\s*" + _NUM_CITE + r"\s+" + _DEFER_VERBS + r"\b", re.IGNORECASE),
    re.compile(
        r"\b(?:as|was|were|been|is|are)\s+(?:previously\s+)?"
        + _DEFER_VERBS
        + r"\s+(?:in|by)\s+(?:refs?\.?\s*)?"
        + _NUM_CITE
        + r"[\s.]*$",
        re.IGNORECASE,
    ),
)
_ET_AL_OR_CITE_RE = re.compile(r"et\s+al\.?|" + _NUM_CITE)
#: Split after a terminator, but never right after "et al." (the period is an
#: abbreviation: "Smith et al. [4] showed ..." is one sentence).
_SENTENCE_SPLIT_RE = re.compile(r"(?<!et al\.)(?<=[.!?])\s+(?=[A-Z\[])")
#: Own-work markers: a sentence reporting the paper's own result is not a
#: deferral even if it also cites earlier work ("..., as previously reported
#: in [12]"), and neither is one with a quantity before the attribution.
_OWN_WORK_RE = re.compile(
    r"\b(?:we|our|ours|here|this\s+(?:work|study|paper)|in\s+this\s+study)\b"
    r"|\d",
    re.IGNORECASE,
)


def _sentence_defers(sentence: str) -> bool:
    s = sentence.strip()
    if _DEFERRAL_RES[0].match(s):
        # Guard the "Surname verb" looseness: need et al. / a bracket cite.
        head = s[: _DEFERRAL_RES[0].match(s).end()]  # type: ignore[union-attr]
        return bool(_ET_AL_OR_CITE_RE.search(head))
    if _DEFERRAL_RES[1].match(s):
        return True
    m = _DEFERRAL_RES[2].search(s)
    return m is not None and not _OWN_WORK_RE.search(s[: m.start()])


def is_proxy_deferral(text: str) -> bool:
    """True when the passage *defers to cited work* instead of evidencing a
    claim itself: every sentence is an attribution ("X et al. reported ...",
    "[12] showed ...", "... as reported in [10-15]"). A passage with even one
    non-deferring sentence is not proxy -- that sentence may carry the claim.
    Empty text is not a deferral (nothing to reject)."""
    sentences = [x for x in _SENTENCE_SPLIT_RE.split(text.strip()) if x.strip()]
    return bool(sentences) and all(_sentence_defers(x) for x in sentences)


#: Most NEW claim hubs one source chunk (a ``pc`` handle) may seed in a
#: single run. gr204874: one dense review paragraph grounded 3 hubs (worst
#: corpus chunk: 12), several near-duplicates or vacuous. A single groundable
#: passage rarely carries more than two or three distinct atomic world-claims;
#: 3 admits a genuine three-atom decomposition (refused whole otherwise, since
#: a partial mint would orphan its composite) while refusing the fourth mint
#: that signals over-mining. Attaches to an existing hub are never counted.
MAX_HUBS_PER_CHUNK_PER_RUN = 3


class MintCap:
    """Per-run tally of new hubs minted per source chunk. One instance per
    run (batch); :meth:`admit` is all-or-nothing so a decomposed group is
    never half-minted (a partial atom set would orphan its composite)."""

    def __init__(self, limit: int = MAX_HUBS_PER_CHUNK_PER_RUN) -> None:
        self.limit = limit
        self._used: dict[str, int] = {}

    def admit(self, source_key: str, n_new: int) -> bool:
        """Reserve ``n_new`` mints against ``source_key``; False (nothing
        reserved) if that would exceed the limit."""
        if n_new <= 0:
            return True
        used = self._used.get(source_key, 0)
        if used + n_new > self.limit:
            return False
        self._used[source_key] = used + n_new
        return True

    def admit_all(self, wanted: dict[str, int]) -> bool:
        """All-or-nothing :meth:`admit` over several source keys: reserves
        every ``{source_key: n_new}`` entry, or none if any would exceed
        the limit."""
        if any(
            self._used.get(k, 0) + n > self.limit for k, n in wanted.items() if n > 0
        ):
            return False
        for k, n in wanted.items():
            self.admit(k, n)
        return True


class MintCapped(BadInput):
    """A mint was refused because its source chunk already seeded
    :data:`MAX_HUBS_PER_CHUNK_PER_RUN` new hubs this run (gr204874)."""


# ── extract_claim — SMALL/local ─────────────────────────────────────────

#: Cap the excerpt fed to the extractor — a claim is a sentence, not a
#: re-read of the whole chunk (mirrors ``quest/claims.py``'s ``_EXCERPT_CHARS``,
#: sized up a little since this extractor also reads for scope terms).
_EXTRACT_EXCERPT_CHARS = 1500

#: Completion cap for every extract call. Without one the openai-compat
#: transport falls back to ``LlmConfig.max_tokens`` (220, the summarizer's
#: gloss budget) and 147 of 275 prod extract replies (30 days to
#: 2026-10-02) stopped at exactly 220 tokens, mid-JSON. Measured: those 147
#: replayed uncapped (local glm-4.7-flash, temperature 0) needed p99 752,
#: max 924 completion tokens; 1536 leaves 66% over the max, since another
#: model can word the same reply longer. The cap bills only generated tokens
#: (reviews/graph-memory-consumers.md §2).
_EXTRACT_MAX_TOKENS = 1536


class ExtractionTruncated(ValueError):
    """The extract reply hit its output cap or has an incomplete object.

    A provider stop reason of ``length``/``max_tokens`` takes precedence
    over parseable JSON. Without that signal, detect either of two arms:

    * the reply opens a top-level object (stripped text, after any code
      fence, begins with ``{``) and the whole text does not parse to one —
      the object was opened and never closed. This catches a cut inside
      ``assertions``, where the router hands back the last complete
      assertion item or nothing (23 prod replies, 2026-10-02);
    * the reply names ``"claims"`` but the parsed payload has no top-level
      ``claims`` key — the router's last-complete-object parse handed back
      an inner claim item.

    Either way the single-object branch would otherwise read the fragment
    as a one-atom extraction, silently dropping every other atom, the
    composite and the not_claims."""


_CODE_FENCE_RE = re.compile(r"^```[A-Za-z]*\s*")


def _top_level_payload(res: Any) -> dict[str, Any] | None:
    """The reply's top-level JSON object, refusing a truncated one.

    Raises :class:`ExtractionTruncated` on a token-cap stop or either
    structural arm documented there.
    ``None`` when nothing parses and the reply never opened an object."""
    stop = getattr(res, "stop_reason", None)
    if stop in {"length", "max_tokens"}:
        raise ExtractionTruncated(f"extract reply cut off (stop_reason={stop})")
    text = res.text or ""
    whole = _parse_json_object(text)
    data = res.data if isinstance(res.data, dict) else None
    router_has_top = isinstance(data, dict) and "claims" in data
    if (
        whole is None
        and not router_has_top
        and _CODE_FENCE_RE.sub("", text.strip()).startswith("{")
    ):
        raise ExtractionTruncated(
            "extract reply cut off: top-level object opened, never closed"
        )
    if not router_has_top:
        if isinstance(whole, dict) and ("claims" in whole or data is None):
            data = whole
    if '"claims"' in text and (not isinstance(data, dict) or "claims" not in data):
        raise ExtractionTruncated(
            "extract reply cut off before its top-level object closed"
        )
    return data


def _route_extract_payload(
    req: LlmRequest, *, origin: str | None = None
) -> tuple[LlmResult, dict[str, Any] | None]:
    """Reject partial verdicts and retry once with twice the measured budget.

    Each attempt goes through route so both caps and stop reasons reach the
    ledger. Check a token stop before dispatch errors: an empty capped reply
    is also an error from the OpenAI transport and needs the larger budget.
    """
    for budget in (_EXTRACT_MAX_TOKENS, 2 * _EXTRACT_MAX_TOKENS):
        res = route(replace(req, max_tokens=budget))
        try:
            if res.error and getattr(res, "stop_reason", None) not in {
                "length",
                "max_tokens",
            }:
                return res, None
            return res, _top_level_payload(res)
        except ExtractionTruncated as exc:
            log.warning(
                "taproot: extract_claim reply truncated (origin=%s, max_tokens=%d): %s",
                origin or "unknown",
                budget,
                exc,
            )
            if budget != _EXTRACT_MAX_TOKENS:
                raise
    raise AssertionError("extraction retry budget exhausted without a result")


_EXTRACT_SYS = (
    "You are a precise scientific claim extractor. Reply with ONLY the "
    "requested JSON object, no prose."
)

#: The self-contained/world-claim/specific/plain-text rules a claim sentence
#: must obey to be read ALONE, without its source passage — shared verbatim
#: between :data:`_EXTRACT_PROMPT` (below) and
#: :mod:`precis.taproot.directed`'s qualify prompt (docs/backlog/
#: taproot-directed-claim-minting.md), so the two never drift into divergent
#: copies of the same rule text. ``claim = null`` here maps to
#: :mod:`.directed`'s ``"claim": null`` / ``supported: false`` convention —
#: the same escape hatch, worded for whichever JSON contract is reading it.
CLAIM_FORM_RULES = """\
Rules — the claim will be read ALONE, without this passage:
1. Self-contained: resolve every "this/these/it/such" from the passage and
   inline the referent. The same goes for temporal/discourse openers that
   point outside the sentence — "Subsequent(ly)", "Previous(ly)",
   "Further", "Earlier", "In contrast", "Similarly", "However", "Also":
   inline what they refer to ("Compared to X, …") or drop the connective.
   If the referent is not in the passage, claim = null.
2. A world-claim: about materials, results, or mechanisms — not about the
   literature or the text itself. If meta-prose wraps real content
   ("properties are commonly tabulated…"), extract the underlying fact
   (the specific properties or values), never the practice; if the passage
   states only the practice, claim = null.
3. Specific: keep the numbers, materials, and conditions the passage
   states; drop empty intensifiers ("extraordinary", "remarkable").
   A value that depends on a state variable carries that variable in the
   claim when the passage (or its surrounding context) states it: applied
   potential WITH its reference electrode ("-0.6 V vs RHE"; for computed
   free energies the potential and model, "at U = 0 V vs RHE
   (computational hydrogen electrode)"), electrolyte and concentration or
   pH, illumination (source, wavelength) for photo results, temperature
   for thermal catalysis. Field defaults (room temperature, ambient
   pressure, adsorption descriptors at 0 V) need not be stated. Never
   invent a condition the text does not state.
4. Plain text, no TeX: the claim renders without a math engine — write
   formulas with UTF-8 sub/superscripts ("C60" -> "C₆₀", "g-C$_3$N$_4$"
   -> "g-C₃N₄", "cm$^2$/Vs" -> "cm²/Vs")."""

#: Why the prompt's mechanism rule is "its own atom + an ``explains`` pair"
#: (P2-13, then the 2026-10-03 causal split,
#: `me691011`): "X because Y" says one
#: fact (X) and its explanation (Y). P2-13 first kept the clause folded into
#: the atom it explains, because the only relation :mod:`precis.taproot.migrate`
#: minted between atoms of a split was ``conjunct-of`` — "these are peers of
#: one bundle" — and splitting a causal clause out under it misrepresented the
#: source as two independent peer facts (pilot: fi176422, fi176399). Migration
#: 0203 added the directed ``explains`` relation (explaining atom -> explained
#: atom), so a mechanism that is itself a self-contained, groundable assertion
#: now gets its own atom and the pair is recorded in the reply's "explains"
#: list. A mechanism too vague to ground alone ("due to its structure") still
#: stays inline in the explained atom — never in "not_claims", never dropped.
#: Contrastive foils are a different thing (the modality rule governs them).
_EXTRACT_PROMPT = (
    """\
Does this passage assert a specific, citable scientific claim (a concrete
result, measurement, definition, capability, or finding), or does it only
point to other work without asserting anything itself (e.g. "See [12]", a
Related-Work sentence that is only a citation list, "several studies exist")?

PASSAGE:
{excerpt}

"""
    + CLAIM_FORM_RULES
    + """

Atomic, by enumeration: each claim you emit must assert exactly ONE
subject-predicate fact. Work in two steps:
  Step 1 — ENUMERATE first, into "assertions": list every distinct
  assertion the passage makes, one entry per subject-predicate fact, in
  the order they appear. If the passage bundles several conjuncts ("X has
  A, B, and C" / "X, which also does Y"), each conjunct is its own entry.
  Do this before you write a single "claim" — emitting atoms without
  enumerating first is how a bundled sentence silently loses conjuncts
  (in practice, every conjunct but the last). A mechanism clause
  ("because…", "due to…") that can stand alone is listed here as its own
  assertion, like any other (see the mechanism rule below).
  Step 2 — EMIT one outcome per enumerated entry: either one self-
  contained atom in "claims" (obeying rules 1-4 above — resolve referents
  per atom, carry its own material/method/quantity/regime, not the
  bundle's), or one entry in "not_claims" if it can't be grounded alone.
  The union of "claims" and "not_claims" must cover every entry in
  "assertions" — dropping an enumerated assertion without recording it in
  either list is an error, never a silent simplification.

A conjunct that is forward-looking ("will enable…", "paves the way for…"),
vague with no concrete referent, or a comparative with no stated comparator
("exceptional", "superior") cannot be grounded as its own atom — put it in
"not_claims" with a one-phrase reason instead of forcing it into a weak
atom.

Modality: a clause asserted only under a counterfactual, hypothetical, or
contrastive foil — "would", "could", "if", "whereas X would…", "absent
Y…" — is not something the passage asserts as true. It must NEVER become a
bare indicative atom. Either give it an explicit regime qualifier that
keeps the hypothetical visible in the claim itself, or — if it names no
factual regime worth keeping — put it in "not_claims" with reason
"counterfactual — not asserted by the source". Never drop the qualifier
and keep the clause as if it were a fact.

Mechanism clauses ("because…", "enabled by…", "due to…", "arises from…")
explain a claim; they are not a peer conjunct. When the mechanism is itself
a self-contained, groundable assertion (it names its own subject and a
specific cause or mechanism), emit it as its OWN atom in "claims" — rules
1-4 apply to it like any atom, so it must name its subject, never "this
mechanism" or "the catalyst" — and record the pair in "explains" as
[explaining atom index, explained atom index], 0-based positions in
"claims" ("X because Y" -> [index of Y, index of X]). An atom you emit for
a mechanism MUST appear in an explains pair; a mechanism atom with no pair
is an error. When the mechanism is too vague to stand alone ("due to its
structure", "because of its properties"), keep it inline in the sentence of
the atom it explains; never put it in "not_claims" and never drop it. A
contrastive foil ("whereas X would…") is not a mechanism — the modality
rule above governs it.

Only return the original sentence as "composite" when it genuinely bundles
two or more groundable-or-rejected parts — an already-atomic passage has no
composite.
(*Absolute* is already handled by the material/method/quantity/regime
scope fields; *Declarative* is implied by normalizing to sentences — this
rule adds *Atomic*, the one AIDA criterion not yet enforced.)

Examples:
- "This strategy has been pursued across the principal families of 2D
  materials."  -> BAD (dangling "This strategy"); with the referent in the
  passage: "Hybridization of fullerenes with 2D materials has been pursued
  across graphene, g-C3N4, TMDs, h-BN, and black phosphorus."
- "The properties of these materials are commonly tabulated for
  comparative reference."  -> claim = null (practice, not a world-claim).
- "Subsequent DFT-D3 calculations reduced the sidewall binding energy to
  +0.74 eV."  -> BAD (subsequent to what?); with the referent in the
  passage: "Including pairwise dispersion corrections (DFT-D3) reduces
  the calculated C₆₀-nanotube sidewall binding energy from ~+1.5 eV to
  +0.74 eV."
- "Single-wall carbon nanocones were observed with opening angles of
  approximately 19, 39, 60, 85, and 113 degrees."  -> GOOD (specific,
  self-contained).
- "Ammonia was produced with a Faradaic efficiency of 85% at -0.5 V vs
  RHE in 0.5 M K₂SO₄ with 0.1 M KNO₃."  -> BAD "The catalyst reaches a
  Faradaic efficiency of 85% for ammonia." (drops potential, reference
  electrode, electrolyte); GOOD "The catalyst reaches a Faradaic
  efficiency of 85% for ammonia at -0.5 V vs RHE in 0.5 M K₂SO₄ with
  0.1 M KNO₃."
- "Graphene exhibits extraordinary tensile strength."  -> weak; if the
  passage states the value, prefer "Graphene exhibits a tensile strength
  of ~130 GPa."
- "Carbon nanomaterials have exceptional mechanical, optoelectronic, and
  physicochemical characteristics and tunability that enable
  next-generation technologies, particularly in advanced electronics." ->
  assertions = [mechanical characteristics, optoelectronic characteristics,
  "enable next-generation technologies", "exceptional"/"particularly in
  advanced electronics"]; splits into atoms for the concrete, groundable
  conjuncts ("Carbon nanomaterials exhibit tunable mechanical
  characteristics.", "Carbon nanomaterials exhibit tunable optoelectronic
  characteristics.", ...); "enable next-generation technologies"
  (forward-looking) and "exceptional"/"particularly in advanced
  electronics" (comparative/vague, no comparator) go to not_claims; the
  original sentence is the composite.
- "The tandem catalyst's two sites operate independently on the shared
  support, whereas in homogeneous solution the same sites would
  immediately neutralize each other."  -> assertions = [the sites operate
  independently on the shared support, the counterfactual homogeneous-
  solution foil]; the first is a claim ("The tandem catalyst's two sites
  operate independently on the shared support."); the "whereas ... would"
  clause is a counterfactual foil, NOT an assertion — it goes to
  not_claims with reason "counterfactual — not asserted by the source".
  Never mint "The sites neutralize each other in homogeneous solution" as
  a fact — that flips the foil into a false indicative claim.
- "Gecko feet adhere to glass because van der Waals forces act between the
  spatulae and the surface."  -> two claims: [0] "Gecko feet adhere to
  glass." [1] "Van der Waals forces act between gecko spatulae and glass."
  with explains = [[1, 0]] (the mechanism explains the adhesion); the
  original sentence is the composite. Had the passage said only "because of
  their structure", that vague clause would stay inline in claim [0] and
  explains would be [].

For each claim you emit: give the normalized sentence, its type, plus any
of material/method/quantity/regime it names (omit keys it doesn't name).
material = the substance/compound the claim is about; method = the named
technique, procedure, or instrument. For a calculation keep the reported
computational method and model (e.g. DFT with PBE, MD with the named force
field) together in method, and retain them in the sentence when they qualify
the result. Do not infer missing details. quantity = a numeric measure with
units ("130 GPa", "450 h⁻¹", "92% yield") — never a bare description or
label; regime = the named condition the claim holds under ("RT", "under
UV", "homogeneous solution"). If the passage asserts nothing groundable at
all, "claims" is an empty list.

"""
    + CLAIM_TYPE_DEFINITIONS
    + """
A landscape claim's material is the CLASS the sentence names ("carbon
nanomaterials"), never the narrower subject of the passage or paper it
appears in — the passage's own subject belongs to the specific claims,
not to the background sentence.

Respond with EXACTLY ONE JSON object, nothing else:
{{
  "assertions": [
    "<each distinct assertion you found in step 1, one per subject-predicate fact>"
  ],
  "claims": [
    {{
      "claim": "<one normalized, atomic sentence>",
      "type": "<"""
    + CLAIM_TYPE_CHOICES
    + """>",
      "material": "<optional>",
      "method": "<optional>",
      "quantity": "<optional>",
      "regime": "<optional>"
    }}
  ],
  "composite": "<original bundling sentence>" | null,
  "not_claims": [
    {{
      "text": "<rejected conjunct, verbatim-normalized>",
      "reason": "<why it can't be grounded>"
    }}
  ],
  "explains": [[<index in "claims" of the explaining claim>, <index of the explained claim>]]
}}
"""
)

_SCOPE_KEYS = ("material", "method", "quantity", "regime")

#: Sane cap on a scope value's length (P1-9). Scope is a short qualifier
#: ("RT", "450 h⁻¹"), not a second sentence — anything longer is the model
#: dumping prose into a scope key rather than the claim text, so drop it
#: rather than let it perturb hub identity (``hub.mint_hub`` feeds scope
#: into ``make_taproot_hub_paper_id``).
_SCOPE_VALUE_MAX_CHARS = 120


def _valid_scope_value(key: str, value: str) -> bool:
    """P1-9: constrain scope values so junk never reaches hub identity
    (``hub.mint_hub``/``make_taproot_hub_paper_id`` feed scope straight
    into the identity key).

    Drop empty or absurdly long values outright. ``quantity`` must contain
    at least one digit — fi176359's ``"rectangular outline"``/``"pin count
    conventions"`` were prose, not measures. Never raises — a bad value is
    dropped, not a reason to fail the whole extraction."""
    if not value or len(value) > _SCOPE_VALUE_MAX_CHARS:
        return False
    if key == "quantity" and not any(ch.isdigit() for ch in value):
        return False
    return True


def _parse_claim_item(item: dict[str, Any]) -> CanonicalClaim | None:
    """Parse one ``{"claim": ..., "material": ..., ...}`` object (a
    ``claims[]`` entry, or the whole payload under the legacy single-object
    shape) into a :class:`CanonicalClaim`, or ``None`` if it carries no
    usable claim text.

    Scope values are validated per :func:`_valid_scope_value` (P1-9) — a
    key with a bad value is dropped, never the whole claim. ``type`` is
    coerced by :func:`coerce_claim_type` — out-of-set → ``None``."""
    claim = item.get("claim")
    if not isinstance(claim, str) or not claim.strip():
        return None
    scope = {}
    for key in _SCOPE_KEYS:
        raw = item.get(key)
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if _valid_scope_value(key, value):
            scope[key] = value
    return CanonicalClaim(
        sentence=claim.strip(),
        scope=scope,
        claim_type=coerce_claim_type(item.get("type")),
    )


def _parse_not_claim(item: dict[str, Any]) -> NotClaim | None:
    """Parse one ``not_claims[]`` entry, or ``None`` if it carries no
    rejected-conjunct text."""
    text = item.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    raw_reason = item.get("reason")
    reason = (
        raw_reason.strip()
        if isinstance(raw_reason, str) and raw_reason.strip()
        else "unspecified"
    )
    return NotClaim(text=text.strip(), reason=reason)


class ExtractionUnavailable(RuntimeError):
    """Raised by :func:`extract_claim_strict` when the dispatch itself
    failed (infra error — transport down, timeout, dead endpoint) rather
    than the model producing a semantic NO-CLAIM. Callers that need to tell
    "the model said nothing groundable" apart from "the model never ran"
    (e.g. a migration dry-run report) should use the strict variant and
    catch this instead of reading :func:`extract_claim`'s empty-extraction
    fail-safe as a verdict.

    Carries the router's :attr:`~precis.utils.llm.router.LlmResult.reason_class`
    and ``retry_at`` when the failure was a routed result (``None`` for a
    cut-off or unparseable reply), so a backfill can say *why* it could
    not decide and *when* re-running is worth it."""

    def __init__(
        self,
        message: str,
        *,
        reason_class: str | None = None,
        retry_at: datetime | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_class = reason_class
        self.retry_at = retry_at


def _unavailable(res: LlmResult) -> ExtractionUnavailable:
    # ``getattr``: tests hand ``route`` stand-ins carrying only
    # ``.error``/``.data``/``.text``.
    return ExtractionUnavailable(
        res.error or "dispatch failed",
        reason_class=getattr(res, "reason_class", None),
        retry_at=getattr(res, "retry_at", None),
    )


def extract_claim(chunk_text: str, *, origin: str | None = None) -> ClaimExtraction:
    """Extract the atomic claims (+ optional composite + rejected conjuncts)
    from ``chunk_text`` — a :class:`ClaimExtraction`.

    SMALL/local tier. Returns the empty extraction
    (``ClaimExtraction.is_empty``) on a pure-pointer/meta chunk, a
    dispatch error, or unparseable model output (fail safe: no claim
    rather than a bad one). A caller needing to tell a real NO-CLAIM apart
    from a dead dispatch should use :func:`extract_claim_strict`.

    Parses ``{"claims": [...], "composite": ..., "not_claims": [...]}``;
    tolerates the legacy ``{"claim": ..., "material": ...}`` single-object
    shape a SMALL-tier model may regress to (degrades to one atom).
    :func:`_coerce_extraction` enforces the invariants either way.

    ``origin`` names the source span (``"dc123"``, ``"ref 456"``) in the
    warning a cut-off reply logs, so the re-extract set can be rebuilt from
    logs alone.
    """
    return _extract_claim_impl(chunk_text, strict=False, origin=origin)


def extract_claim_strict(chunk_text: str) -> ClaimExtraction:
    """Like :func:`extract_claim`, but raises :class:`ExtractionUnavailable`
    on a dispatch error instead of degrading to the empty extraction.

    Conflating an infra failure with a semantic NO-CLAIM produced the
    agent-host dry-run's all-``no-claim`` garbage report when every call
    ECONNREFUSED'd. Unparseable-but-successful output still degrades to
    the empty extraction — the model *did* respond, so that is a genuine
    no-claim — except a cut-off reply (:class:`ExtractionTruncated`), which
    raises like a dispatch error.
    """
    return _extract_claim_impl(chunk_text, strict=True)


def extract_claim_strict_big(chunk_text: str) -> ClaimExtraction:
    """Like :func:`extract_claim_strict`, but dispatches at :data:`Tier.BIG`
    (P2-10, ``docs/backlog/taproot-migration-extraction-quality-gates.md``)
    — selective escalation of extractions SMALL got wrong
    (``lossy``/``nested``/``no-claim``), not a blanket bump; the caller
    (``taproot migrate``'s escalation path) decides which hubs qualify.
    """
    return _extract_claim_impl(chunk_text, strict=True, tier=Tier.BIG)


#: Wall-clock ceiling for one MEDIUM-tier extraction call. One-shot JSON
#: over a single sentence — generous headroom over the observed ~30-90 s
#: subagent-probe latencies, well under the BIG chain's observed multi-minute
#: stalls (fi176812's timeout).
_MEDIUM_EXTRACT_TIMEOUT_S = 240.0

#: Wall-clock ceiling for one strict SMALL-tier extraction call. Without it a
#: local rung gets the router's 30 s judge cap (``_SMALL_LOCAL_TIMEOUT_S``,
#: there for fast failover to a hosted rung), which a cold-loading local model
#: (qwen3-next-80b on llama-swap, claims-and-evidence-8) overruns on its first
#: call; a strict caller would then fail that passage as unavailable. The
#: non-strict path keeps the fast cap: it degrades to empty anyway.
_SMALL_STRICT_EXTRACT_TIMEOUT_S = 120.0

#: Pause before retrying a dispatch error. The fast exits correlate with
#: host load (dense flakes exactly while a container gate saturated the
#: cores, 2026-08-15) — an immediate retry lands in the same spike. Tests
#: monkeypatch this to 0.
_FLAKE_RETRY_BACKOFF_S = 5.0


def extract_claim_strict_medium(chunk_text: str) -> ClaimExtraction:
    """Like :func:`extract_claim_strict`, but dispatches at
    :data:`Tier.MEDIUM` with an additional format-flake guard on top of the
    strict dispatch-error contract — routed through :func:`route`
    (budget-metered, logs ``llm_call_log`` like every other call in this
    module). Model is steerable via the operator ``llm.chain.medium`` row
    (:func:`precis.utils.llm.router.resolve_model` at ``Tier.MEDIUM``), not
    ``PRECIS_MODEL_HAIKU``.

    Format-flake guard, two retryable shapes (each re-asked at most once):

    * **Dispatch timeout**: raises :class:`ExtractionUnavailable`
      immediately, never retried — retrying a 240s stall would double it
      for nothing.
    * **Dispatch error, not a timeout**: retried once after
      :data:`_FLAKE_RETRY_BACKOFF_S`; a repeat raises
      :class:`ExtractionUnavailable`.
    * **Unparseable reply**: retried once; a repeat raises
      :class:`ExtractionUnavailable` — persistent off-contract output is
      infra-grade failure, never a NO-CLAIM.
    * **Empty-empty JSON** (no atoms and no ``not_claims`` on non-empty
      input): retried once; a repeat is accepted as a genuine NO-CLAIM.

    The guard lives only here, not the per-chunk SMALL backfill path,
    where genuine no-claim chunks are common and a blanket retry would
    double their cost.
    """
    text = (chunk_text or "").strip()
    if not text:
        return _EMPTY_EXTRACTION
    if is_proxy_deferral(text):
        log.info(
            "taproot: extract_claim rejected proxy-grounded passage "
            "(origin=%s): defers to cited work",
            "unknown",
        )
        return _EMPTY_EXTRACTION
    excerpt = text[:_EXTRACT_EXCERPT_CHARS]
    prompt = _EXTRACT_PROMPT.format(excerpt=excerpt)

    extraction = _EMPTY_EXTRACTION
    for attempt in range(2):
        try:
            res, data = _route_extract_payload(
                LlmRequest(
                    tier=Tier.MEDIUM,
                    messages=[
                        {"role": "system", "content": _EXTRACT_SYS},
                        {"role": "user", "content": prompt},
                    ],
                    prompt=prompt,
                    source="taproot:extract-medium",
                    timeout_s=_MEDIUM_EXTRACT_TIMEOUT_S,
                )
            )
        except ExtractionTruncated as exc:
            raise ExtractionUnavailable(str(exc)) from exc
        if res.error:
            if res.timed_out:
                raise _unavailable(res)
            if attempt == 0:
                log.info(
                    "taproot: medium-tier extract dispatch failed: %s — "
                    "retrying once in %.0fs (format-flake guard)",
                    res.error,
                    _FLAKE_RETRY_BACKOFF_S,
                )
                time.sleep(_FLAKE_RETRY_BACKOFF_S)
                continue
            raise _unavailable(res)

        if not isinstance(data, dict):
            if attempt == 0:
                log.info(
                    "taproot: medium-tier extract reply had no parseable "
                    "JSON — retrying once (format-flake guard)"
                )
                continue
            raise ExtractionUnavailable("no parseable JSON")

        extraction = _extraction_from_payload(data, excerpt)
        if not (extraction.is_empty and not extraction.not_claims):
            return extraction
        if attempt == 0:
            log.info(
                "taproot: medium-tier extraction came back empty-empty on "
                "non-empty input — retrying once (format-flake guard)"
            )
    return extraction


def _extract_claim_impl(
    chunk_text: str,
    *,
    strict: bool,
    tier: Tier = Tier.SMALL,
    origin: str | None = None,
) -> ClaimExtraction:
    """Shared body of :func:`extract_claim` / :func:`extract_claim_strict` /
    :func:`extract_claim_strict_big` — see those for the behavioral
    contract; ``strict`` controls only whether a dispatch error raises
    (:class:`ExtractionUnavailable`) or degrades to the empty extraction;
    ``tier`` controls only which model capability the dispatch targets."""
    text = (chunk_text or "").strip()
    if not text:
        return _EMPTY_EXTRACTION
    if is_proxy_deferral(text):
        log.info(
            "taproot: extract_claim rejected proxy-grounded passage "
            "(origin=%s): defers to cited work",
            origin or "unknown",
        )
        return _EMPTY_EXTRACTION
    excerpt = text[:_EXTRACT_EXCERPT_CHARS]
    prompt = _EXTRACT_PROMPT.format(excerpt=excerpt)
    try:
        res, data = _route_extract_payload(
            LlmRequest(
                tier=tier,
                messages=[
                    {"role": "system", "content": _EXTRACT_SYS},
                    {"role": "user", "content": prompt},
                ],
                prompt=prompt,
                source="taproot:extract"
                if tier is Tier.SMALL
                else "taproot:extract-big",
                timeout_s=(
                    _SMALL_STRICT_EXTRACT_TIMEOUT_S
                    if strict and tier is Tier.SMALL
                    else None
                ),
            ),
            origin=origin,
        )
    except ExtractionTruncated as exc:
        # Still cut off after the larger-budget retry: never accept an atom
        # from the fragment. Strict backfill leaves the span un-checkpointed.
        if strict:
            raise ExtractionUnavailable(str(exc)) from exc
        return _EMPTY_EXTRACTION
    if res.error:
        log.warning("taproot: extract_claim dispatch failed: %s", res.error)
        if strict:
            raise _unavailable(res)
        return _EMPTY_EXTRACTION
    if not isinstance(data, dict):
        return _EMPTY_EXTRACTION
    return _extraction_from_payload(data, excerpt)


def _extraction_from_payload(data: dict[str, Any], excerpt: str) -> ClaimExtraction:
    """Parse a model-response payload dict into a :class:`ClaimExtraction` —
    the transport-independent half of extraction, shared by
    :func:`_extract_claim_impl` and :func:`extract_claim_strict_medium`."""
    raw_claims = data.get("claims")
    if isinstance(raw_claims, list):
        atoms: list[CanonicalClaim] = []
        #: raw ``claims[]`` position -> index into ``atoms`` (an unparseable
        #: item shifts every later atom, so the model's own "explains"
        #: indices must be remapped, not trusted).
        atom_index: dict[int, int] = {}
        for raw_i, item in enumerate(raw_claims):
            if isinstance(item, dict):
                parsed = _parse_claim_item(item)
                if parsed is not None:
                    atom_index[raw_i] = len(atoms)
                    atoms.append(parsed)
        not_claims = []
        for item in data.get("not_claims") or []:
            if isinstance(item, dict):
                parsed_nc = _parse_not_claim(item)
                if parsed_nc is not None:
                    not_claims.append(parsed_nc)
        composite = None
        raw_composite = data.get("composite")
        if isinstance(raw_composite, str) and raw_composite.strip():
            composite = CanonicalClaim(sentence=raw_composite.strip(), scope={})
        _log_assertion_arity_drift(data.get("assertions"), atoms, not_claims)
        return _coerce_extraction(
            atoms,
            composite,
            not_claims,
            source_sentence=excerpt,
            explains=_parse_explains(data.get("explains"), atom_index),
        )

    # Legacy single-object degrade: {"claim": ..., "material": ...}.
    single = _parse_claim_item(data)
    if single is None:
        return _EMPTY_EXTRACTION
    return ClaimExtraction(atoms=(single,), composite=None, not_claims=())


def _parse_explains(
    raw: Any, atom_index: dict[int, int]
) -> tuple[tuple[int, int], ...]:
    """Parse the reply's ``"explains": [[explaining, explained], ...]`` into
    atom-index pairs.

    Absent / ``null`` / empty -> ``()`` (a reply that predates the field is
    not an error). Anything else the model got wrong — a non-list value, an
    entry that is not a two-integer list, an index naming no parsed claim
    (``atom_index`` maps the model's ``claims[]`` positions to the surviving
    atoms') — becomes one :data:`BAD_EXPLAINS_PAIR` so the migration gate
    holds the extraction; the parser never raises and never silently drops a
    pair the model meant. Duplicates collapse, order is kept."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        return (BAD_EXPLAINS_PAIR,)
    pairs: list[tuple[int, int]] = []
    for entry in raw:
        pair = BAD_EXPLAINS_PAIR
        if (
            isinstance(entry, (list, tuple))
            and len(entry) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in entry)
        ):
            src, dst = atom_index.get(entry[0]), atom_index.get(entry[1])
            if src is not None and dst is not None:
                pair = (src, dst)
        if pair not in pairs:
            pairs.append(pair)
    return tuple(pairs)


def _log_assertion_arity_drift(
    raw_assertions: Any, atoms: list[CanonicalClaim], not_claims: list[NotClaim]
) -> None:
    """P1-5 telemetry: the prompt forces an enumerate-then-emit step (the
    model lists ``assertions`` before emitting ``claims``/``not_claims``).
    Diagnostic only — never changes the extraction result. A mismatch
    between the enumerated count and ``len(atoms) + len(not_claims)``
    signals the model skipped (or mis-split) something it enumerated —
    an early warning for the recency-drop failure mode P1-5 targets,
    without gating on a heuristic that doesn't know sentence semantics."""
    if not isinstance(raw_assertions, list):
        return
    enumerated = len(raw_assertions)
    emitted = len(atoms) + len(not_claims)
    if enumerated != emitted:
        log.info(
            "taproot: extract_claim enumerated %d assertion(s) but emitted "
            "%d claim(s)/not_claim(s) — possible dropped conjunct",
            enumerated,
            emitted,
        )


def _parse_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort JSON-object parse, tolerating surrounding prose.

    Fallback for a transport (like the SMALL/litellm path) whose
    ``LlmResult.data`` extraction missed — mirrors ``quest/claims.py``'s
    ``_extract_json``, but for a JSON *object* instead of an array.
    """
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass
    a, b = text.find("{"), text.rfind("}")
    if 0 <= a < b:
        try:
            parsed = json.loads(text[a : b + 1])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


# ── block — no model, ANN over the card index ───────────────────────────


def block(
    claim: CanonicalClaim,
    store: Store,
    embedder: Any,
    *,
    k: int = 10,
    embedder_name: str = "bge-m3",
) -> list[MergeCandidate]:
    """The ``k`` nearest existing ``TAPROOT:claim`` hubs to ``claim`` — no
    model.

    Embeds ``claim.sentence`` with ``embedder``
    (:class:`~precis.embedder.Embedder`-shaped: ``embed_one(text) ->
    list[float]``) and ANN-retrieves over ``TAPROOT:claim``-tagged
    findings' ``finding_body`` (``ord=0``) embeddings. Empty when no
    tagged hub exists yet.

    **Body chunk, not ``card_combined``**: no pass in this codebase emits
    a hub's card (``finding`` doesn't set ``emits_card``, and taproot's
    system writer never emits one), so the card index would be mostly
    empty and, where populated, off-content
    (``docs/backlog/claim-hub-definition-divergence.md``). The body chunk
    needs no new machinery — every hub has one, and
    :func:`~precis.taproot.hub.refine_claim_sentence` replaces it via
    DELETE+INSERT so the embed cascade re-runs on every reword
    (self-healing, never drifting). Watched by
    ``workers/health_digest.py::_check_claim_hub_dedup_index``.

    ``store``/``embedder`` are explicit, injected params — testable with a
    fake store/mock embedder, no import-time DB/model dependency.
    """
    try:
        vector = embedder.embed_one(claim.sentence)
    except EmbedderUnavailable as exc:
        # Fail closed: skipping the ANN lookup would mint a duplicate hub.
        log.warning(
            "canon.block: embedder unavailable (%s); retry_after_s=%s",
            exc,
            exc.retry_after_s,
        )
        n = exc.retry_after_s
        wait = f"~{n:g} s" if n is not None else "a little"
        raise Upstream(
            "claim-hub dedup needs the embedder, which is unavailable "
            f"({exc}); nothing was minted (a mint without the dedup lookup "
            "would create a duplicate hub)",
            next=f"wait {wait} and retry the same call; retry_after_s={n}",
        ) from exc
    # NB: :func:`claim_hub_predicate_sql` has no ``rt.expires_at`` filter,
    # while ``workers/health_digest.py::_check_claim_hub_dedup_index`` —
    # which watches this query's coverage invariant, and keeps its own
    # literal copy of this predicate rather than importing it (see that
    # helper's docstring) — does filter it. Inert today: nothing sets an
    # expiry on ``TAPROOT:claim``. If that ever changes, the two disagree
    # about which hubs are live and the health check will report coverage
    # against a different denominator than the retrieval it guards. Unify
    # both at that point; do not add the filter here on spec, since this
    # is the hot dedup path.
    sql = f"""
        SELECT r.ref_id, r.title, (ce.vector <=> %(vec)s::vector) AS dist
        FROM refs r
        JOIN chunks c ON c.ref_id = r.ref_id AND c.ord = 0
                     AND c.chunk_kind = 'finding_body'
                     AND c.retired_at IS NULL
        JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id
                                AND ce.embedder = %(embedder)s
                                AND ce.status = 'ok'
        WHERE r.kind = 'finding' AND r.retired_at IS NULL
          AND {claim_hub_predicate_sql()}
        ORDER BY ce.vector <=> %(vec)s::vector ASC
        LIMIT %(k)s
    """
    params = {
        "vec": vector,
        "embedder": embedder_name,
        "k": k,
        **CLAIM_HUB_PREDICATE_PARAMS,
    }
    with store.pool.connection() as conn:
        _prepare_filtered_ann(conn, k)
        rows = conn.execute(sql, params).fetchall()
    return [
        MergeCandidate(hub_ref_id=int(r[0]), claim=str(r[1]), distance=float(r[2]))
        for r in rows
    ]


def nearest_hubs(
    sentence: str,
    scope: dict[str, str] | None,
    store: Store,
    embedder: Any,
    *,
    k: int = 10,
) -> list[MergeCandidate]:
    """The ``k`` nearest existing claim hubs to ``sentence``/``scope`` — a
    thin wrapper over :func:`block` that builds the :class:`CanonicalClaim`
    for a caller that only has raw sentence text, not a claim already in
    hand.

    Two callers: the hub-mint dedup cascade's ``view='similar'``
    (``handlers/finding.py``, read-only "what's near this hub" query —
    ``scope`` there is the hub's own ``meta['scope']``) and the web
    approve form's nearest-claims panel (docs/backlog/read-for-question-
    loop.md slice 3). Neither builds a :class:`CanonicalClaim` itself, so
    this saves every caller from importing that constructor just to call
    :func:`block`.
    """
    claim = CanonicalClaim(sentence=sentence, scope=dict(scope or {}))
    return block(claim, store, embedder, k=k)


# ── dedup_judge — MEDIUM, the crux ──────────────────────────────────────

_DEDUP_SYS = (
    "You are a precise scientific claim comparator. Reply with ONLY the "
    "requested JSON object, no prose."
)

# Feeds the same rubric that produced tests/fixtures/taproot/ (see its
# README): equivalent -> same, broader/narrower/orthogonal -> different,
# contradicts -> contradicts. Judge and fixture key share definitions so the
# eval harness (eval_canon.py) is measuring the real prompt, not a proxy.
_DEDUP_PROMPT = """\
Here are two scientific claims. Decide their relationship:

SAME       — they state the exact same fact under the same conditions
             (material/method/quantity/regime), differing only in wording
             or in extra descriptive detail that restates the same finding.
             This does NOT extend to a specific quantitative formula,
             numeric value, or named mechanism that one claim asserts and
             the other does not — that added specificity is a narrower
             claim (see DIFFERENT).
CONTRADICTS — they assert mutually exclusive conclusions about the same
             material and quantity under shared conditions and with
             comparable methods. For ranges (pressure, temperature, ...),
             check whether both conclusions apply within the overlap.
             Trends over adjacent intervals can coexist even if the
             intervals share an endpoint. A claim about a trend and a
             calculation explaining that trend can also coexist. Use
             DIFFERENT when the regimes or methods make the claims
             incomparable.
DIFFERENT  — anything else: a genuinely distinct claim, a broader/narrower
             claim, a different scope, or claims about different things
             entirely (even if they sound superficially similar or share a
             method/definition). In particular, a specific quantitative
             formula, value, or mechanism is NARROWER than the general or
             qualitative principle it instantiates: a general trend and the
             specific formula that quantifies it are DIFFERENT, not the same
             fact stated in more detail.

When in doubt about equivalence or contradiction, use DIFFERENT.
For example, measured negative c-axis compressibility from 0 to 0.15 GPa
and positive c-axis compressibility explained by a calculated angle plateau
from 0.15 to 0.6 GPa are DIFFERENT.

CLAIM A: {claim_a}

CLAIM B: {claim_b}

Respond with EXACTLY ONE JSON object, nothing else:
{{
  "verdict": "same" | "different" | "contradicts",
  "confidence": <float 0.0-1.0>,
  "rationale": "<one sentence>"
}}
"""


def _coerce_verdict(data: dict[str, Any] | None, *, default_rationale: str) -> Verdict:
    """Normalize a raw model JSON payload into a :class:`Verdict`.

    Bias-safe on any malformed/missing field: an unrecognized/missing
    ``verdict`` degrades to ``"different"`` (never a silent ``"same"``),
    confidence coerces to ``0.0`` (never a silent high-confidence merge) on
    a bad value, and clamps to ``[0.0, 1.0]``.
    """
    verdict: Verdict3 = "different"
    confidence = 0.0
    rationale = default_rationale
    if isinstance(data, dict):
        raw_verdict = data.get("verdict")
        if raw_verdict in ("same", "different", "contradicts"):
            verdict = raw_verdict
        raw_confidence = data.get("confidence")
        if isinstance(raw_confidence, int | float) and not isinstance(
            raw_confidence, bool
        ):
            confidence = max(0.0, min(1.0, float(raw_confidence)))
        raw_rationale = data.get("rationale")
        if isinstance(raw_rationale, str) and raw_rationale.strip():
            rationale = raw_rationale.strip()
    return Verdict(verdict=verdict, confidence=confidence, rationale=rationale)


def dedup_judge(a: str, b: str) -> Verdict:
    """THE crux call — is claim ``a`` the same as claim ``b``, different, or
    a contradiction? MEDIUM tier, one bounded pairwise judgment.

    Returns ``"same"`` for the same fact under the same conditions.
    ``"contradicts"`` requires mutually exclusive conclusions about the
    same material and quantity under overlapping conditions and with
    comparable methods. Use ``"different"`` for other pairs, including
    trends over adjacent intervals that only share an endpoint. A dispatch
    response that is unparseable degrades to ``"different"`` at
    confidence 0.0, never a silent ``"same"``. A dispatch error is NOT a
    verdict: it returns ``verdict="error"`` (confidence 0.0) so a transient
    failure can't read as "different" and mint a duplicate hub. An EMPTY
    reply (no text, no parsed data) is likewise an error: the model said
    nothing (a transport that 200s with blank content produced ~1360 of
    them, gr464672), so there is no judgment to degrade — reading it as
    "different" silently switched dedup off. A non-empty but unparseable
    reply stays "different": the model did answer, just not in a shape we
    can read, and the bias is toward not merging.

    A judged verdict records the rung that produced it: ``judge`` is
    ``"<rung transport>:<model>"`` off the dispatch result, and the same
    marker is appended to ``rationale`` as `` [judge: <judge>]`` so a
    persisted rationale names its judge — the audit trail for the
    ``taproot:dedup`` quota fallback (gr639347), which can land the call
    on a different rung than rung 0.
    """
    prompt = _DEDUP_PROMPT.format(claim_a=a, claim_b=b)
    res = route(
        LlmRequest(
            tier=Tier.MEDIUM,
            messages=[
                {"role": "system", "content": _DEDUP_SYS},
                {"role": "user", "content": prompt},
            ],
            prompt=prompt,
            source="taproot:dedup",
        )
    )
    if res.error:
        log.warning("taproot: dedup_judge dispatch failed: %s", res.error)
        return Verdict(
            verdict="error",
            confidence=0.0,
            rationale=f"dispatch error: {res.error}",
        )
    if not res.data and not (res.text or "").strip():
        log.warning("taproot: dedup_judge got an empty model reply")
        return Verdict(verdict="error", confidence=0.0, rationale="empty model reply")
    data = res.data or _parse_json_object(res.text)
    v = _coerce_verdict(data, default_rationale="unparseable model output")
    # Stamp the rung that judged it — ``rung_transport`` names the wire the
    # failover walk actually landed (``None`` when no ladder stamped it);
    # ``model`` the rung's own model. ``getattr`` tolerates a partial
    # result stub; an absent field reads "?". Error verdicts above return
    # early and carry no judge — nothing judged.
    judge = (
        f"{getattr(res, 'rung_transport', None) or '?'}:"
        f"{getattr(res, 'model', None) or '?'}"
    )
    v["judge"] = judge
    v["rationale"] = f"{v['rationale']} [judge: {judge}]"
    return v


# Prod MEDIUM dedup runs cloud haiku over the ``claude_p`` transport: one
# ``claude -p`` subprocess per call, ~10 s, no resource slot. The cap bounds
# that subprocess burst on the MCP host (two rounds for a typical k≈8)
# rather than any slot count. A failed judgment is retried once, then
# :func:`place` refuses the mint (``Upstream``).
JUDGE_MAX_WORKERS = 4

#: Candidates with a *measured* cosine distance (bge-m3) farther than this
#: from the query claim are "different" on the embedding alone — no
#: ``taproot:dedup`` LLM call (gr698985: claim.dedup was the week's top LLM
#: cost, ~$283 of $335, with ``block`` offering all k=10 neighbours to the
#: judge however far). Looser than :data:`CONTAINMENT_MAX_DISTANCE` (0.30,
#: a related-not-same pair sat at 0.294); it is a cost policy, not a proof
#: that no true match lies beyond it. Candidates without a measured distance
#: (``MergeCandidate.measured`` False) are always judged. This cutoff covers
#: only ``taproot:dedup``; ``taproot:containment`` and ``taproot:merge-confirm``
#: (all task ``claim.dedup``) still go through the router. The default
#: ``embedding`` mode enables this cutoff. The exact-kind setting
#: ``llm.decide.kind.claim.dedup`` can restore LLM judging for every pair.
DEDUP_MAX_DISTANCE = 0.35


def judge_candidate(
    sentence: str,
    cand: MergeCandidate,
    judge_fn: Callable[[str, str], Verdict],
    *,
    max_distance: float | None = DEDUP_MAX_DISTANCE,
) -> Verdict:
    """One candidate's verdict: ``"different"`` from the embedding distance
    alone in embedding mode when measured distance exceeds ``max_distance``
    (``None`` disables), else ``judge_fn(sentence, cand.claim)``."""
    if (
        max_distance is not None
        and cand.measured
        and cand.distance > max_distance
        and decide.mode_for(decide.CLAIM_DEDUP_KIND) == decide.EMBEDDING_MODE
    ):
        return Verdict(
            verdict="different",
            confidence=1.0,
            rationale=(
                f"embedding distance {cand.distance:.3f} > {max_distance:g}"
                " [judge: embedding]"
            ),
            judge="embedding",
        )
    return judge_fn(sentence, cand.claim)


def judge_candidates(
    sentence: str,
    candidates: list[MergeCandidate],
    judge_fn: Callable[[str, str], Verdict] = dedup_judge,
    *,
    max_workers: int = JUDGE_MAX_WORKERS,
    on_retry: Callable[[], None] | None = None,
    max_distance: float | None = DEDUP_MAX_DISTANCE,
) -> list[tuple[MergeCandidate, Verdict]]:
    """Judge every candidate (:func:`judge_candidate`) concurrently and
    return ``(candidate, verdict)`` pairs in candidate
    order — the input :func:`place` takes.

    Each judgment is an independent MEDIUM-tier call, so running the k
    from :func:`block` one after another made the hub-mint door cost k
    model round trips (94-182 s for ``put(kind='finding', supporters=)``
    in prod, 2026-09-27..10-01); concurrently it costs about one. Every
    task runs in its own copy of the caller's :mod:`contextvars` context so
    the router still sees the caller's session / tick attribution. An
    exception from any judgment propagates, as the serial loop did.
    ``on_retry`` observes each scheduled retry, including concurrent calls.

    In embedding mode, a measured distance farther than ``max_distance``
    (``None`` disables) gets a ``"different"`` verdict from the embedding
    alone, with no ``judge_fn`` call; unmeasured candidates and the near
    band are judged by ``judge_fn``.
    """

    def judge_once(cand: MergeCandidate) -> Verdict:
        v = judge_candidate(sentence, cand, judge_fn, max_distance=max_distance)
        if v["verdict"] == "error":
            if on_retry is not None:
                on_retry()
            log.warning(
                "taproot: dedup judgment errored, retrying once: %s", v["rationale"]
            )
            v = judge_fn(sentence, cand.claim)
        return v

    if len(candidates) <= 1:
        return [(cand, judge_once(cand)) for cand in candidates]
    workers = min(max_workers, len(candidates))
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="dedup-judge"
    ) as pool:
        futures = [
            pool.submit(contextvars.copy_context().run, judge_once, cand)
            for cand in candidates
        ]
        return [
            (cand, fut.result()) for cand, fut in zip(candidates, futures, strict=True)
        ]


def merge_candidates(
    candidates: list[MergeCandidate], extra: list[MergeCandidate]
) -> list[MergeCandidate]:
    """ANN candidates plus a supplementary recall list whose distances are
    placeholders (same-passage neighbours, campaign-lexical hits — anything
    ``block`` did not measure). An overlap — a hub in BOTH lists — keeps its
    ANN distance but turns ``measured=False``, so the ``DEDUP_MAX_DISTANCE``
    cost cutoff never skips the judge for it: a supplementary list exists to
    catch matches the ANN missed, so letting an overlap hub fall through to a
    mint re-opens the duplicate the recall was added to prevent (gr698985
    review). Non-overlapping extras append in order."""
    extra_ids = {c.hub_ref_id for c in extra}
    seen = {c.hub_ref_id for c in candidates}
    return [
        replace(c, measured=False) if c.hub_ref_id in extra_ids else c
        for c in candidates
    ] + [c for c in extra if c.hub_ref_id not in seen]


# ── containment_judge — MEDIUM, the agent put door's second look ────────

#: Hub-mint (agent put door) neighbours farther than this cosine distance
#: are not offered to :func:`containment_judge` (same-passage neighbours
#: bypass it). 0.30 covers the calibration pair fi530867/fi350175 (0.294);
#: recalibrate with me690507 item 3.
CONTAINMENT_MAX_DISTANCE = 0.30
#: At most this many ANN neighbours go to the containment judge per put.
CONTAINMENT_MAX_CANDIDATES = 3

ContainmentKind = Literal["same", "component", "generalization", "different"]
CONTAINMENT_KINDS: tuple[str, ...] = (
    "same",
    "component",
    "generalization",
    "different",
)

_CONTAINMENT_SYS = (
    "You are a precise scientific claim comparator. Reply with ONLY the "
    "requested JSON object, no prose."
)

_CONTAINMENT_PROMPT = """\
An author is about to add NEW CLAIM as its own claim hub. EXISTING CLAIM is
a claim hub already in the corpus. Decide how they relate:

SAME           — the same fact under the same conditions, differing only in
                 wording or restated detail.
COMPONENT      — NEW CLAIM is one atomic piece of EXISTING CLAIM: the
                 existing claim is a compound that asserts NEW CLAIM
                 together with other findings. The existing claim must
                 itself state NEW CLAIM's content; sharing a dataset,
                 calculation campaign, material or paper does not make one
                 claim a component of the other.
GENERALIZATION — NEW CLAIM is a broader or narrower statement of the same
                 finding (one contains the other, same subject and
                 conditions family), so that two hubs would double-count it.
DIFFERENT      — a genuinely distinct claim, a different scope, or only
                 topically related.

Default to DIFFERENT unless the overlap is clear. If each claim could be
true while the other is false, the claims are DIFFERENT. For example,
reproducing an experimental peak splitting and reporting how many spectra
were simulated are DIFFERENT, even for the same simulation campaign. If the
existing claim asserts both the reproduction and the count, reproduction
alone is a COMPONENT. A different material, method, quantity or regime
makes the claims DIFFERENT.

NEW CLAIM: {new}

EXISTING CLAIM: {existing}

Respond with EXACTLY ONE JSON object, nothing else:
{{
  "verdict": "same" | "component" | "generalization" | "different",
  "confidence": <float 0.0-1.0>,
  "rationale": "<one sentence>"
}}
"""


class ContainmentVerdict(TypedDict):
    """One :func:`containment_judge` outcome. ``"error"`` is a dispatch
    failure, not a verdict (the caller retries once, then refuses)."""

    verdict: ContainmentKind | Literal["error"]
    confidence: float
    rationale: str


def containment_judge(new: str, existing: str) -> ContainmentVerdict:
    """Is ``new`` the same as, a component of, or a generalization of the
    existing hub claim ``existing`` — or different? MEDIUM tier, one bounded
    pairwise call. Separate from :func:`dedup_judge` (whose prompt and eval
    fixtures stay frozen); only the agent put door calls it.

    Bias-safe like :func:`dedup_judge`: unparseable output -> ``different``
    at confidence 0.0; a dispatch failure or empty reply -> ``error``.
    """
    prompt = _CONTAINMENT_PROMPT.format(new=new, existing=existing)
    res = route(
        LlmRequest(
            tier=Tier.MEDIUM,
            messages=[
                {"role": "system", "content": _CONTAINMENT_SYS},
                {"role": "user", "content": prompt},
            ],
            prompt=prompt,
            source="taproot:containment",
        )
    )
    if res.error:
        log.warning("taproot: containment_judge dispatch failed: %s", res.error)
        return ContainmentVerdict(
            verdict="error", confidence=0.0, rationale=f"dispatch error: {res.error}"
        )
    if not res.data and not (res.text or "").strip():
        return ContainmentVerdict(
            verdict="error", confidence=0.0, rationale="empty model reply"
        )
    data = res.data or _parse_json_object(res.text)
    verdict: ContainmentKind = "different"
    confidence = 0.0
    rationale = "unparseable model output"
    if isinstance(data, dict):
        if data.get("verdict") in CONTAINMENT_KINDS:
            verdict = data["verdict"]
        raw_conf = data.get("confidence")
        if isinstance(raw_conf, int | float) and not isinstance(raw_conf, bool):
            confidence = max(0.0, min(1.0, float(raw_conf)))
        raw_rat = data.get("rationale")
        if isinstance(raw_rat, str) and raw_rat.strip():
            rationale = raw_rat.strip()
    return ContainmentVerdict(
        verdict=verdict, confidence=confidence, rationale=rationale
    )


def judge_containment(
    sentence: str,
    candidates: list[MergeCandidate],
    judge_fn: Callable[[str, str], ContainmentVerdict] = containment_judge,
    *,
    max_workers: int = JUDGE_MAX_WORKERS,
    on_retry: Callable[[], None] | None = None,
) -> list[tuple[MergeCandidate, ContainmentVerdict]]:
    """Run ``judge_fn(sentence, cand.claim)`` per candidate concurrently, one
    retry on ``error`` (as :func:`judge_candidates`); candidate order kept.
    A candidate still errored after the retry raises :class:`Upstream` —
    an unjudged neighbour must not read as "different" and mint a duplicate.
    ``on_retry`` observes each scheduled retry, including concurrent calls.
    """

    def once(claim: str) -> ContainmentVerdict:
        v = judge_fn(sentence, claim)
        if v["verdict"] == "error":
            if on_retry is not None:
                on_retry()
            v = judge_fn(sentence, claim)
        return v

    if not candidates:
        return []
    if len(candidates) == 1:
        out = [(candidates[0], once(candidates[0].claim))]
    else:
        with ThreadPoolExecutor(
            max_workers=min(max_workers, len(candidates)),
            thread_name_prefix="containment-judge",
        ) as pool:
            futures = [
                pool.submit(contextvars.copy_context().run, once, c.claim)
                for c in candidates
            ]
            out = [(c, f.result()) for c, f in zip(candidates, futures, strict=True)]
    errored = [v for _, v in out if v["verdict"] == "error"]
    if errored:
        raise Upstream(
            f"containment judge failed on {len(errored)}/{len(out)} neighbours "
            f"after retry ({errored[0]['rationale']}); hub not minted — retry",
            next='retry the same create {"path": "finding/put"} (the judge is transient; nothing was '
            "written). If it keeps failing, dedup='force' mints without the "
            "neighbour check, or dedup=False skips dedup entirely — use "
            "either only once you have looked for the duplicate yourself",
        )
    return out


# ── merge_confirm — BIG, only on a risky same ───────────────────────────

_MERGE_CONFIRM_SYS = (
    "You are a skeptical scientific claim auditor, double-checking a "
    "proposed merge. Reply with ONLY the requested JSON object, no prose."
)

_MERGE_CONFIRM_PROMPT = """\
A cheaper model proposed merging these two claims as the SAME fact, but
was not confident. Scrutinize this proposed merge carefully: is it truly
the same fact under the same conditions (material/method/quantity/regime),
or does it differ in a way the cheaper model missed? Merging two claims
that are not really the same fuses distinct facts under one hub — the
dangerous error. If you are not clearly confident it's the same, say so.

CLAIM A: {claim_a}

CLAIM B: {claim_b}

Respond with EXACTLY ONE JSON object, nothing else:
{{
  "verdict": "same" | "different" | "contradicts",
  "confidence": <float 0.0-1.0>,
  "rationale": "<one sentence>"
}}
"""


def merge_confirm(claim_a: str, claim_b: str) -> Verdict:
    """Re-check a low-confidence ``dedup_judge`` ``"same"`` — BIG tier, rare
    (only called from :func:`place` on a risky merge).

    Same bias-safe degrade as :func:`dedup_judge`: any dispatch/parse
    failure returns ``"different"`` at confidence 0.0, never a silent
    confirmation.
    """
    prompt = _MERGE_CONFIRM_PROMPT.format(claim_a=claim_a, claim_b=claim_b)
    res = route(
        LlmRequest(
            tier=Tier.BIG,
            messages=[
                {"role": "system", "content": _MERGE_CONFIRM_SYS},
                {"role": "user", "content": prompt},
            ],
            prompt=prompt,
            source="taproot:merge-confirm",
        )
    )
    if res.error:
        log.warning("taproot: merge_confirm dispatch failed: %s", res.error)
        return _coerce_verdict(None, default_rationale=f"dispatch error: {res.error}")
    data = res.data or _parse_json_object(res.text)
    return _coerce_verdict(data, default_rationale="unparseable model output")


# ── place — deterministic branching ─────────────────────────────────────


def place(
    claim: CanonicalClaim,
    judged: list[tuple[MergeCandidate, Verdict]],
    *,
    confidence_threshold: float = MERGE_CONFIDENCE_THRESHOLD,
    merge_confirm_fn: Any = merge_confirm,
) -> Placement:
    """Decide where ``claim`` lands, given its judged candidates.

    Branching (deterministic, in priority order):

    1. Any ``"same"`` at/above ``confidence_threshold`` -> **attach** to the
       first such candidate (``judged`` is expected in :func:`block`'s
       distance order, so "first" = closest).
    2. Else any ``"same"`` below threshold -> re-check the closest one via
       :func:`merge_confirm` (BIG). Confirmed (``"same"`` at/above
       threshold) -> **attach**; not confirmed -> **needs_review** (design
       #16: a risky merge is never auto-applied — the caller should file a
       ``kind='todo'``, not attach or silently drop it).
    3. Else any ``"contradicts"`` **at/above ``confidence_threshold``** ->
       **new_contradicts**, linked to the first such candidate — files a
       non-blocking ``disputes`` open question, never the adjudication-only
       ``contradicts`` (docs/backlog/disputes-edge-nonblocking-
       disagreement.md D3). Below threshold -> **new**, unlinked, with the
       suspicion recorded in ``reason`` only — see the block comment below
       for why the threshold still gates the write even though the edge no
       longer blocks anything.
    4. Else -> **new**.

    ``judged`` may be empty (``block`` found no candidates) -> **new**.
    ``merge_confirm_fn`` is injectable for tests (default
    :func:`merge_confirm`, a real BIG dispatch).

    Raises :class:`~precis.errors.Upstream` when any candidate's judgment
    is still ``"error"`` (dispatch failed after :func:`judge_candidates`'
    retry): an unjudged candidate must not read as "different" and mint a
    duplicate hub, so the caller retries the whole placement.
    """
    errored = [v for _, v in judged if v["verdict"] == "error"]
    if errored:
        raise Upstream(
            f"dedup judge failed on {len(errored)}/{len(judged)} candidates "
            f"after retry ({errored[0]['rationale']}); hub not minted — retry"
        )
    same_high = [
        (cand, v)
        for cand, v in judged
        if v["verdict"] == "same" and v["confidence"] >= confidence_threshold
    ]
    if same_high:
        cand, _ = same_high[0]
        return Placement(
            action="attach",
            hub_ref_id=cand.hub_ref_id,
            reason="confirmed same (high confidence)",
        )

    same_low = [(cand, v) for cand, v in judged if v["verdict"] == "same"]
    if same_low:
        cand, v = same_low[0]
        confirm = merge_confirm_fn(claim.sentence, cand.claim)
        if (
            confirm["verdict"] == "same"
            and confirm["confidence"] >= confidence_threshold
        ):
            return Placement(
                action="attach",
                hub_ref_id=cand.hub_ref_id,
                reason=f"merge-confirmed: {confirm['rationale']}",
            )
        return Placement(
            action="needs_review",
            hub_ref_id=cand.hub_ref_id,
            reason=(
                f"low-confidence same (dedup={v['confidence']:.2f}) not "
                f"confirmed by merge-confirm: {confirm['rationale']}"
            ),
        )

    contradicts = [
        (cand, v)
        for cand, v in judged
        if v["verdict"] == "contradicts" and v["confidence"] >= confidence_threshold
    ]
    if contradicts:
        cand, v = contradicts[0]
        return Placement(
            action="new_contradicts",
            contradicts_hub_ref_id=cand.hub_ref_id,
            reason=v["rationale"],
        )

    # A sub-threshold ``"contradicts"`` mints the hub *unlinked*, even
    # though the edge ``new_contradicts`` would file is now the free,
    # non-blocking ``disputes`` — never ``contradicts``, which is
    # adjudication-only (Part 2) and unfileable here
    # (docs/backlog/disputes-edge-nonblocking-disagreement.md D1-D4). The
    # asymmetry this comment used to describe as a publication-blocking
    # risk stops mattering at the gate under that split; the threshold
    # still gates the *write* for a narrower reason — an unconfirmed single
    # MEDIUM-tier verdict is exactly the kind of noise the systematic
    # filer (``claim-conflict-search``) is supposed to surface
    # deliberately, at scale, not this ingest-time side door on any
    # confidence at all. The sibling ``same`` branch already spends a
    # second BIG call before acting on low confidence; this branch took
    # ``judged[0]`` at *any* confidence and never confirmed.
    #
    # Nothing surfaced the asymmetry because the edge had never once been
    # written — :func:`block` retrieved over ``card_combined``, which covered
    # 187 of 1,524 live hubs (2026-08-20 prod count), so ``place`` almost
    # never saw a candidate to judge and prod held zero machine-written
    # hub<->hub disputes/contradicts rows. Repointing that index at
    # ``finding_body`` takes coverage to 100% and makes this branch reachable
    # for the first time; the threshold is what keeps that repair from
    # turning into a corpus-wide wave of unreviewed disputes noise.
    unconfirmed = [(cand, v) for cand, v in judged if v["verdict"] == "contradicts"]
    if unconfirmed:
        _, v = unconfirmed[0]
        return Placement(
            action="new",
            reason=(
                f"unconfirmed contradiction (confidence={v['confidence']:.2f} < "
                f"{confidence_threshold}), minted unlinked: {v['rationale']}"
            ),
        )

    return Placement(action="new", reason="no matching or contradicting candidate")


__all__ = [
    "CLAIM_FORM_RULES",
    "CLAIM_HUB_PREDICATE_PARAMS",
    "CONTAINMENT_MAX_CANDIDATES",
    "CONTAINMENT_MAX_DISTANCE",
    "MAX_HUBS_PER_CHUNK_PER_RUN",
    "MERGE_CONFIDENCE_THRESHOLD",
    "NONEMPIRICAL_ARTIFACT_TYPES",
    "NOT_HYPOTHESIS_PREDICATE_PARAMS",
    "NOT_NONEMPIRICAL_PREDICATE_PARAMS",
    "STATUS_CANONICAL",
    "STATUS_NAMESPACE",
    "TAPROOT_CLAIM",
    "TAPROOT_NAMESPACE",
    "TAPROOT_REVIEW",
    "CanonicalClaim",
    "ClaimExtraction",
    "ContainmentVerdict",
    "ExtractionUnavailable",
    "MergeCandidate",
    "MintCap",
    "MintCapped",
    "NotClaim",
    "Placement",
    "Verdict",
    "block",
    "claim_hub_predicate_sql",
    "claim_sha",
    "containment_judge",
    "dedup_judge",
    "extract_claim",
    "extract_claim_strict",
    "extract_claim_strict_big",
    "is_proxy_deferral",
    "judge_candidate",
    "judge_candidates",
    "judge_containment",
    "merge_candidates",
    "merge_confirm",
    "nearest_hubs",
    "not_hypothesis_predicate_sql",
    "not_nonempirical_predicate_sql",
    "place",
]
