"""Layer-A mechanical mint validators — pure code, no LLM.

The spec's gate checklist, mechanical subset (each docstring cites its
entry): contradicts-edge; primary-source hearsay (:func:`check_primary_source`
— unheld/awaiting/declared source, needs-acquisition body prose, review-title
by genre); quote verbatim-containment; snip uniqueness; structured-field
containment; schema lint (claim/composite/hypothesis/report/definition
shape, :func:`check_claim_sentence`, :func:`check_nonempirical`); quantity-bound presence; llm-attribution;
``pdf_sha256`` uniqueness; publish-row cardinality; drift
(:func:`check_drift`); topo/mint-order (:func:`check_mint_order`);
computed-evidence standing (:func:`check_computed` — a ``pathway``
citation whose pin moved, whose magnitude no longer matches, or that
carries no pin refuses the mint).

Every check lives in the cheapest layer that can catch it; failures
auto-route (a hygiene defect points at its gripe/backlog item, a grounding
defect back to decomposition) rather than asking a human — Layer C sees
only survivors. Layer-B LLM verification (`qualify_claim` one-way fit, the
cross-binding prompt) is deliberately NOT here: those are derived-queue
worker jobs, and stacking more LLM review inside the mint path was
explicitly rejected.

Ordering matters only for #1: the ``contradicts`` gate
(:func:`check_contradicts`) is SQL-cheap and runs first — a hub carrying a
live adjudicated ``contradicts`` edge (D1,
docs/backlog/disputes-edge-nonblocking-disagreement.md: any live
``contradicts`` edge touching the hub, either direction, any counterpart
kind) is visible internally, unpublishable externally, and spending
anything further on it would be waste. A ``disputes`` edge is the
non-blocking open-question complement (:func:`precis.nanopub.evidence.
open_disputes`) and never reaches this gate at all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from precis import computed_sources
from precis.errors import BadInput
from precis.nanopub import evidence as ev
from precis.nanopub import snip as sniplib
from precis.nanopub.vocab import QUANTITY_BOUNDS
from precis.store.types import Tag
from precis.taproot import eligibility
from precis.taproot.canon import NONEMPIRICAL_ARTIFACT_TYPES
from precis.taproot.hub import human_rejected
from precis.taproot.notation import lint_notation
from precis.taproot.review_like import proceedings_venue, venue_vetoed
from precis.taproot.sentence_lint import lint_claim_sentence
from precis.utils import handle_registry
from precis.utils.title_body import is_known_placeholder_title

if TYPE_CHECKING:
    from precis.store import Store


@dataclass(frozen=True, slots=True)
class GateViolation:
    """One failed gate: machine-routable ``gate`` slug + human line."""

    gate: str
    message: str


#: ``refs.meta`` key marking a hub whose mint payload an agent prepared and
#: parked (the hypothesis-proposal door). Mirrors — literally, as a string,
#: because importing it would cycle (handlers import this module locally for
#: exactly that reason) — ``handlers/_finding_hypothesis.py::
#: META_PROPOSED_PAYLOAD``; a test pins the two equal. Its presence is what
#: makes the ``llm-attribution`` gate bite: an agent-prepared payload must
#: name its authoring model(s), while a payload a human typed from scratch
#: (no parked marker) stays exempt.
META_PROPOSED_PAYLOAD = "proposed_payload"


#: The Phase-1 enforcement-asymmetry split
#: (`me691969`): ``lint_notation`` /
#: ``lint_claim_sentence`` ADVISE everywhere (authoring, reword) and BLOCK
#: only here, at approve/sign. This frozenset is the single place that
#: decides block-vs-advise per lint code, so widening or narrowing the
#: split is a one-line, auditable edit rather than scattered call-site
#: logic — deliberately not derived from the lint modules themselves.
#:
#: BLOCKED — admissibility/grammar codes (a sentence failing these must
#: never become a published artifact) plus every notation code that is
#: *unambiguously wrong*: there is no excuse for 'kOhm' or '1e-6' surviving
#: to approve. Most are also mechanically fixable by ``normalize_notation``;
#: ``tex-residue`` is the exception — it blocks on sight, but only the
#: simple ``$_{60}$``/``$^{2}$`` forms auto-fix, and a fragment like
#: ``\mu_B$`` has no closed rewrite and waits for a human. Blocking does not
#: imply auto-fixable; it implies no correct sentence looks like this.
#:
#: NOT blocked (advisory only — judgment calls or informational, must
#: never gate a mint): ``two-denominator-solidus`` (deciding which
#: factors move under a negative exponent is judgment, not transcription),
#: ``formula-ascii-subscript`` (detector-only: ~23% of naive matches are
#: nomenclature, not stoichiometry — crown ethers ``DB18C6``, functionals
#: ``B3LYP``, ``S22``, vitamin ``B12``, point group ``C4``),
#: ``approx-spacing``, ``tilde-approximation``, every ``scope-*`` code, and
#: ``past-tense``/``present-perfect`` (2026-08-19 tense standard —
#: machine-undecidable which reading applies, per
#: ``sentence_lint``'s tense docstring; ``past-passive`` is the one tense
#: code blocked, since a bare "study happened" passive with no result
#: stated is never a claim), and ``unsupported-term`` (a notation-shaped
#: claim term absent from every quoted passage and the source title —
#: ``docs/backlog/claim-terms-absent-from-quotes.md``; a claim that
#: generalizes past a quote's literal wording is sometimes exactly right,
#: so the reviewer must see the flag, never be stopped by it. This code
#: NEVER joins the blocking set), and ``numeral-absent`` (a claim numeral
#: matching no numeral of the grounding text -- gr250034; derived values
#: and image-only numbers are accepted false positives. NEVER blocking.)
_BLOCKING_LINT_CODES: frozenset[str] = frozenset(
    {
        # lint_claim_sentence — admissibility + grammar
        "not-falsifiable",
        "dangling-reference",
        "multi-assertion",
        "no-evidence-verb",
        "no-epistemic-mode",
        "over-long",
        "author-name",
        "no-terminal-period",
        "em-dash",
        "past-passive",
        # lint_notation — deterministically fixable
        "ascii-plusminus",
        "ascii-micro",
        "ascii-degrees",
        "ascii-ohm",
        "ascii-angstrom",
        "ascii-micrometre",
        "e-notation",
        "digit-grouping",
        "ascii-multiplication",
        "ascii-x-multiplier",
        "hyphen-numeric-range",
        "caret-exponent",
        "ascii-minus-exponent",
        "tex-residue",
    }
)

#: Blocking codes that do not apply to a given artifact type — a *scope*
#: table, not a loosening of ``_BLOCKING_LINT_CODES`` (a ``claim`` still
#: faces the full set, and any type absent here does too: the default is
#: strict, so a new artifact type fails closed).
#:
#: ``hypothesis`` is exempt from the epistemic pair because the pair asks
#: "how was this established?" and a hypothesis, by definition, was not.
#: No measurement exists yet: the mode lives in the artifact type plus
#: ``precis:testableBy``, which ``run_mint_gates`` already requires by
#: schema-lint — so the requirement moves to a field that can actually be
#: checked rather than being dropped. Enforcing it on the sentence is
#: worse than useless: the cheapest way to satisfy "name a technique that
#: showed this" for a conjecture is to write one that did not, which
#: manufactures exactly the false attribution the gate exists to prevent.
#: Witness: ``docs/reference/nanopub-example/qi-hypothesis-scaled-
#: switching.trig``, this repo's own reference hypothesis, fails the gate
#: today on ``no-epistemic-mode`` alone.
#:
#: ``composite`` is deliberately NOT listed. It has the same shape of
#: argument (a composite cites no paper — its trust derives worst-of-atoms,
#: and the ``composite-shape`` gate already requires the ``conjunct-of``
#: atoms that carry the modes), so exempting it from ``no-epistemic-mode``
#: is a one-line addition here. It is left strict pending a decision,
#: because unlike a hypothesis a composite *does* assert something
#: established, and the failure mode of exempting it — a conjunction that
#: names no mode at all — has not been measured against the corpus.
#:
#: ``report`` and ``definition`` are exempt from the same pair for the same
#: structural reason — neither asserts a measurement ("Canatu supplies
#: films to OEMs"; "negatively curved carbon frameworks are called
#: schwarzites" have no method to name) — but unlike a hypothesis they do
#: not get the exemption for free: :func:`check_nonempirical` replaces the
#: pair with checks that can fail. The measurement behind that choice
#: (prod export, 2026-10-02, 3,641 live claim hubs, 2,468 failing this
#: gate): 2,268 fail the epistemic pair, and exactly 5 of those are
#: genuinely non-empirical (2 reports, 3 definitions). The other ~2,260 are
#: empirical claims missing a method token — the very failure the pair
#: exists to catch — so a type that exempted by inference (a verb or a
#: genre word in the sentence) would be an escape hatch for the 2,260
#: serving 5 hubs. Hence: the type is explicit and approve-only (never
#: inferred, never accepted at mint/put, so a reword sweep cannot move a
#: failing claim into it), the replacement checks look at the SOURCE as
#: well as the sentence, and ``report``/``definition`` approvals per week
#: are counted on the nanopub overview so a growing hatch is visible.
_NONEMPIRICAL_LINT_EXEMPTION: frozenset[str] = frozenset(
    {"no-epistemic-mode", "no-evidence-verb"}
)
_ARTIFACT_LINT_EXEMPTIONS: dict[str, frozenset[str]] = {
    "hypothesis": frozenset({"no-epistemic-mode", "no-evidence-verb"}),
    "report": _NONEMPIRICAL_LINT_EXEMPTION,
    "definition": _NONEMPIRICAL_LINT_EXEMPTION,
}

#: ``report`` — attribution verbs (the sentence says a source said it).
#: Matched on the sentence AFTER the genre tokens are blanked, so the noun
#: in "conference reports" is not read as the verb "reports".
_REPORT_ATTRIBUTION_RE = re.compile(
    r"\b(?:reports|reported|states|stated|announces|announced|"
    r"describes|described)\b|\baccording\s+to\b",
    re.IGNORECASE,
)

#: ``report`` — the closed source-genre list. The genre stands in for the
#: method token ("a 2014 conference report" is *how this is known*). The
#: SOURCE must agree (:func:`check_report_sources`); this half only makes
#: the sentence say what the artifact is.
_REPORT_GENRE_RE = re.compile(
    r"\b(?:conference\s+(?:report|paper)|company\s+report|annual\s+report|"
    r"technical\s+report|press\s+release|SEC\s+filing|data[\s-]?sheet|"
    r"product\s+announcement|white\s+paper|website)s?\b",
    re.IGNORECASE,
)

#: ``definition`` — a definitional copula.
_DEFINITION_COPULA_RE = re.compile(
    r"\b(?:is|are)\s+(?:called|termed|defined\s+as|known\s+as|named)\b|"
    r"\brefers?\s+to\b|\bdenotes?\b",
    re.IGNORECASE,
)

#: Crossref ``type`` of a paper that is a journal article — the one genre a
#: ``report`` may not be grounded in. A journal article is a finding by
#: genre; a report quoting one would be a measured claim wearing the
#: type that skips the method check.
_JOURNAL_ARTICLE = "journal-article"


def requested_nonempirical_type(payload: dict[str, Any]) -> str | None:
    """The approve payload's explicit ``artifact_type`` (``'report'`` or
    ``'definition'``), ``None`` when absent. Anything else is a
    :class:`~precis.errors.BadInput`. Split out so
    :func:`precis.nanopub.mint.approve` can refuse a bad value BEFORE its
    review-time reword touches the hub."""
    requested = payload.get("artifact_type")
    if requested is None:
        return None
    if requested not in NONEMPIRICAL_ARTIFACT_TYPES:
        raise BadInput(
            f"artifact_type={requested!r} — the approve payload accepts "
            f"only {' | '.join(repr(t) for t in NONEMPIRICAL_ARTIFACT_TYPES)} "
            "here (claim/composite are derived from the hub's edges, "
            "hypothesis from payload `hypothesis`)",
            options=list(NONEMPIRICAL_ARTIFACT_TYPES),
        )
    return str(requested)


def resolve_artifact_type(bundle: ev.HubBundle, payload: dict[str, Any]) -> str:
    """Which artifact type this mint is —
    ``'claim' | 'composite' | 'hypothesis' | 'report' | 'definition'``.

    :attr:`~precis.nanopub.evidence.HubBundle.artifact_type` only ever says
    ``claim`` or ``composite``: those are derived from the hub's edges
    (``conjunct-of`` or not). ``hypothesis`` is a mint-time shape with no
    edge to derive it from, so it is known only from the payload.
    ``report`` / ``definition`` are known only from the approve payload's
    ``artifact_type`` key — explicit, never inferred from the sentence, and
    never accepted at mint/put (``mint_hub`` and ``put(kind='finding')``
    refuse it). Any other ``artifact_type`` value, or a combination the
    types do not allow (a hypothesis or a composite cannot also be a
    report), is a :class:`~precis.errors.BadInput`, not a silent fallback
    to ``claim`` — a typo must not publish under the strict set unnoticed
    nor under the wrong one.

    One function because three call sites need the same answer and now
    *disagreeing* would be a silent defect rather than a cosmetic one:
    :func:`run_mint_gates` scopes the blocking lint by this value, while
    :func:`precis.nanopub.mint.approve` stores it on the publish row and the
    ``mint-preflight`` view prints it. A preflight that says ``hypothesis``
    over gates run as ``claim`` is exactly the sort of lie a shared resolver
    makes impossible."""
    requested = requested_nonempirical_type(payload)
    if requested is not None:
        if payload.get("hypothesis"):
            raise BadInput(
                f"artifact_type={requested!r} with hypothesis=true — a "
                f"conjecture is not also a {requested}",
            )
        if bundle.artifact_type == "composite":
            raise BadInput(
                f"artifact_type={requested!r} on a composite hub — a "
                f"{requested} is grounded in its own quoted passage, a "
                "composite cites no paper (its atoms carry the grounding)",
            )
        return requested
    if payload.get("hypothesis"):
        return "hypothesis"
    return bundle.artifact_type


def run_mint_gates(
    store: Store,
    bundle: ev.HubBundle,
    payload: dict[str, Any],
    *,
    hub_meta: dict[str, Any] | None = None,
    at_sign: bool = False,
    frozen: bool = False,
    provenance_body: str | None = None,
) -> list[GateViolation]:
    """All Layer-A gates over one hub's frozen mint ``payload`` (the
    publish row's ``grounding`` envelope: ``passages`` / ``fields`` /
    ``motivation`` / ``testable_by`` / ``hanging`` / ``llm_models``).
    Returns every
    violation, not just the first — the review surface shows the full
    list; mint proceeds only on an empty return.

    ``at_sign`` adds the mint-order gate (#15): approval order is free
    (a composite's text can freeze before its atoms sign), only *mint*
    order is constrained — a composite signs after its atoms.

    ``frozen`` marks a payload that has ALREADY been approved (sign, the
    CLI re-check of a stored row): a ``web`` passage carrying its frozen
    ``content_sha256`` whose chunk has since vanished (a refresh with
    changed bytes replaces the page's chunks) is checked against its frozen
    quote and sha instead of being refused; drift is a display notice,
    never a void (:func:`_check_frozen_web_passage`). Only web gets this; a
    paper or datasheet passage whose chunk vanished still refuses.

    ``provenance_body`` overrides ``bundle.body`` for the acquisition
    gate's prose arm ONLY (:func:`check_primary_source` — the one check
    that reads a *state of the world*, is this hub's primary source in
    the corpus, rather than the text being published).
    :func:`precis.nanopub.mint.approve` passes the hub's PRE-reword body
    there: a review-time reword replaces ``finding_body`` with the new
    sentence, so gating the post-reword body would let the reword launder
    the harvester's "not in corpus" note out of a claim on the very call
    that approves it. Every other gate stays on ``bundle``: the
    sentence-shaped lints must see exactly the text that gets frozen and
    signed."""
    violations: list[GateViolation] = []

    # 1 — contradicts-edge gate (first; SQL-cheap; worst-of applies).
    violations += check_contradicts(store, bundle)

    # Computed evidence (pathway citations) still stands: superseded or
    # key-drifted compute is revoked evidence, and a stated barrier that
    # no longer matches the pathway's own graph fails the magnitude
    # re-check — both refuse rather than signing over them. Runs for
    # every artifact type. At approve it reads the hub's live edges; a
    # frozen payload that carries the approve-time pin set (`computed`)
    # is checked on that set instead, so a later recompute cannot change
    # an approved claim's evidence (Reto 2026-10-16, ruling 3a). Computed
    # source contracts the payload carries (``computed_sources``) are
    # shape-checked on the live payload and — once frozen — re-checked
    # against the frozen pin set, so a signed artifact is never silently
    # retargeted onto evidence it was not approved over.
    frozen_computed = frozen_computed_pins(payload) if frozen else None
    violations += check_computed(
        bundle,
        frozen_pins=frozen_computed,
        source_contracts=payload.get("computed_sources"),
    )

    # Definition-only evidence: the shared eligibility predicate refused the
    # edge (graph-node-trust-state slice 2a), so it cannot back a published
    # claim. Runs for every artifact type.
    violations += check_definition_only_evidence(bundle)

    # Resolved before the sentence lint, not just before the schema arm:
    # the blocking set is scoped by artifact type
    # (`_ARTIFACT_LINT_EXEMPTIONS`).
    artifact_type = resolve_artifact_type(bundle, payload)

    # claim-sentence lint, blocking half (2026-08-19 corpus remediation,
    # Phase 1). Advisory codes are deliberately not surfaced here — see
    # check_claim_sentence's docstring.
    violations += check_claim_sentence(bundle.sentence, artifact_type=artifact_type)
    # Report/definition: the replacement for the exempted epistemic pair.
    violations += check_nonempirical(
        store, bundle.sentence, artifact_type, list(payload.get("passages") or [])
    )

    # 2 + 16 — eligibility / rejection memo. A person's rejection only: the
    # judges' per-source "does not support" memo shares the key (human_rejected).
    if human_rejected(hub_meta):
        violations.append(
            GateViolation(
                "rejected-memo",
                "hub carries meta.taproot_rejected — a human rejected this "
                "claim; the canonicalizer must not resurface it and mint "
                "must not publish it",
            )
        )

    passages = list(payload.get("passages") or [])
    fields = dict(payload.get("fields") or {})
    hanging = bool(payload.get("hanging"))

    # 6 — schema lint: quote presence is gated by artifact type.
    if artifact_type == "hypothesis":
        if bundle.computed:
            violations.append(
                GateViolation(
                    "schema-lint",
                    "hypothesis with computed (pathway) evidence — a "
                    "hypothesis has no supporting evidence by definition "
                    "(motivation, not evidence); re-mint as a claim or "
                    "detach the pathway edge",
                )
            )
        if passages:
            violations.append(
                GateViolation(
                    "schema-lint",
                    "hypothesis with grounding passages — a hypothesis has "
                    "no supporting passage by definition (motivation, not "
                    "evidence); re-mint as a claim or drop the quotes",
                )
            )
        if not payload.get("testable_by"):
            violations.append(
                GateViolation(
                    "schema-lint",
                    "hypothesis without precis:testableBy — the "
                    "discriminating experiment is what separates a "
                    "conjecture from vibes",
                )
            )
        if not payload.get("motivation"):
            violations.append(
                GateViolation(
                    "schema-lint",
                    "hypothesis without precis:motivation prose naming the "
                    "inferential leap",
                )
            )
    elif artifact_type in NONEMPIRICAL_ARTIFACT_TYPES:
        # No `hanging` escape: the replacement checks read the source, so a
        # report/definition with no grounded passage has nothing to check.
        if not passages:
            violations.append(
                GateViolation(
                    "schema-lint",
                    f"{artifact_type} without a grounding quote — a "
                    f"{artifact_type} is stated by its source, so it needs "
                    "the quoted passage (quote + snip validated against the "
                    "source); there is no hanging form of this type",
                )
            )
    elif artifact_type == "claim":
        # A standing computed edge grounds a claim (Reto 2026-10-16,
        # ruling 1a): a computed-only claim mints non-hanging.
        computed_grounds = (
            bool(frozen_computed)
            if frozen_computed is not None
            else any(e.evidence_tier for e in bundle.computed)
        )
        if not passages and not hanging and not computed_grounds:
            violations.append(
                GateViolation(
                    "schema-lint",
                    "claim without a grounding quote — no source, no atom. "
                    "Either ground it (quote + snip validated against the "
                    "paper, or a standing computed pathway edge) or mint "
                    "explicitly hanging "
                    "(provenance-unresolved; publish preflight will block "
                    "it until the original-paper hunt lands)",
                )
            )
    elif artifact_type == "composite":
        if passages:
            violations.append(
                GateViolation(
                    "schema-lint",
                    "composite with direct grounding passages — a composite "
                    "cites no paper; its trust derives worst-of-atoms",
                )
            )
        if not bundle.conjunct_atoms:
            violations.append(
                GateViolation(
                    "composite-shape",
                    "composite with no conjunct-of atoms — a composite claim "
                    "is expressed as its derivation "
                    "(atom ∧ atom → claim), never a flat sentence",
                )
            )

    # 7 (quantity bound) — review feedback 2026-08-15.
    if fields.get("quantity") and not fields.get("quantity_bound"):
        violations.append(
            GateViolation(
                "quantity-bound",
                "quantity value without bound semantics — state whether "
                f"{fields['quantity']!r} is exact, an upper bound, a lower "
                "bound, or an approx-range",
            )
        )
    if fields.get("quantity_bound") and fields["quantity_bound"] not in QUANTITY_BOUNDS:
        violations.append(
            GateViolation(
                "quantity-bound",
                f"unknown quantity_bound {fields['quantity_bound']!r} "
                f"(allowed: {', '.join(QUANTITY_BOUNDS)})",
            )
        )

    # 17 — LLM attribution (2026-08-24, fi211520 post-mortem: the first
    # published artifact carries no llmModel triple although an LLM
    # authored both sentence and payload). Envelope key `llm_models` is a
    # list of model-id strings; sign folds it into the pubinfo software
    # node. Presence of the parked-payload marker on the hub is the
    # "an agent prepared this" signal — those payloads MUST attribute.
    llm_models = payload.get("llm_models")
    if llm_models is not None and (
        not isinstance(llm_models, list)
        or not llm_models
        or not all(isinstance(m, str) and m.strip() for m in llm_models)
    ):
        violations.append(
            GateViolation(
                "llm-attribution",
                f"llm_models={llm_models!r} — must be a non-empty list of "
                "model-id strings (e.g. ['claude-fable-5'])",
            )
        )
    elif (hub_meta or {}).get(META_PROPOSED_PAYLOAD) is not None and not llm_models:
        violations.append(
            GateViolation(
                "llm-attribution",
                "agent-prepared payload (parked proposal on the hub) with no "
                "llm_models — name the authoring model id(s) in the "
                "envelope; a machine-written artifact that hides its author "
                "is refused at sign",
            )
        )

    violations += check_primary_source(bundle, payload, provenance_body=provenance_body)

    # Per-passage gates (3, 4, 8, and the 2026-08-15 hearsay gate).
    for i, passage in enumerate(passages, start=1):
        violations += _check_passage(store, i, passage, frozen=frozen)

    # 5 — structured-field containment (fi176435 "2–30 GPa" class).
    # `quantity` stays quote-strict: a number the quote does not state is
    # the overclaim. `material` / `method` are scope words an abstract or
    # title often states better than the one quoted sentence (gr530995), so
    # they also pass on the passages' full chunks, the bundle's grounding
    # chunks, or the cited sources' title / abstract. A frozen payload only
    # gains the legacy (pre-fold) match — never stricter.
    quotes = [str(p.get("quote") or "") for p in passages]
    wide: list[str] | None = None
    for key in ("material", "method", "quantity"):
        value = fields.get(key)
        if not value:
            continue
        scope_word = key != "quantity"
        if _field_in(str(value), quotes, frozen, whole_token_short=scope_word):
            continue
        if scope_word:
            if wide is None:
                wide = _evidence_texts(store, bundle, passages)
            if _field_in(str(value), wide, frozen, whole_token_short=True):
                continue
            where = (
                "any sourceQuote, the quoted passages' chunk text, the "
                "grounding chunks, or the cited sources' title/abstract"
            )
        else:
            where = "any sourceQuote of this artifact"
        violations.append(
            GateViolation(
                "field-containment",
                f"structured field {key}={value!r} is not contained in "
                f"{where} — a field the evidence doesn't state is an "
                "overclaim",
            )
        )

    # 15 — mint-order: a composite SIGNS only after its atoms are signed
    # (approval order stays free).
    if at_sign and artifact_type == "composite":
        violations += check_mint_order(store, bundle)

    return violations


#: A scope value this short ("Co", "Si", "Au") is matched as whole tokens,
#: not a substring — "Co" must not pass on "cost", "Si" on "is".
_SHORT_FIELD_CHARS = 3


def _word_tokens(text: str, *, legacy: bool) -> list[str]:
    """``snip.tokens`` with hyphen-joined tokens split ("co-doped" -> co, doped)."""
    return [w for t in sniplib.tokens(text, legacy=legacy) for w in t.split("-")]


def _has_token_run(needle: list[str], hay: list[str]) -> bool:
    n = len(needle)
    return any(hay[i : i + n] == needle for i in range(len(hay) - n + 1))


def _field_in(
    value: str, texts: list[str], frozen: bool, *, whole_token_short: bool = False
) -> bool:
    """Fold-match ``value`` inside any of ``texts``; a frozen payload also
    passes on the legacy (pre-fold) comparison it was approved under.
    ``whole_token_short`` makes a value of <= :data:`_SHORT_FIELD_CHARS`
    characters match whole tokens only (``material`` / ``method``)."""
    if whole_token_short and len(value.strip()) <= _SHORT_FIELD_CHARS:
        for legacy in (False, True) if frozen else (False,):
            needle = _word_tokens(value, legacy=legacy)
            if needle and any(
                _has_token_run(needle, _word_tokens(t, legacy=legacy))
                for t in texts
                if t
            ):
                return True
        if sniplib.tokens(value):
            return False
    return any(
        sniplib.contains_verbatim(value, t)
        or (frozen and sniplib.contains_verbatim(value, t, legacy=True))
        for t in texts
        if t
    )


def _evidence_texts(
    store: Store, bundle: ev.HubBundle, passages: list[dict[str, Any]]
) -> list[str]:
    """The wider evidence text a ``material`` / ``method`` field may be
    stated in: each passage's full chunk, ``bundle.grounding_chunks``, and
    the title + ``meta['abstract']`` of the papers the passages quote
    (``refs`` rows only — no new query path)."""
    ids = [
        c
        for c in (integral_chunk_id(p.get("chunk_id")) for p in passages)
        if c is not None
    ]
    passage_chunks = ev.fetch_chunks(store, ids) if ids else []
    texts = [c.text for c in [*passage_chunks, *bundle.grounding_chunks]]
    # Title / abstract speak only for the quoted passages' own papers — a
    # grounding chunk from another paper contributes its text, not its title.
    ref_ids = sorted({c.ref_id for c in passage_chunks})
    refs = store.fetch_refs_by_ids(ref_ids) if ref_ids else {}
    for ref in refs.values():
        texts.append(ref.title or "")
        abstract = (ref.meta or {}).get("abstract")
        if isinstance(abstract, str):
            texts.append(abstract)
    return texts


def check_nonempirical(
    store: Store,
    sentence: str,
    artifact_type: str,
    passages: list[dict[str, Any]],
) -> list[GateViolation]:
    """The replacement checks for a ``report`` / ``definition`` (see
    :data:`_ARTIFACT_LINT_EXEMPTIONS` for why these two types exist and why
    they are approve-only). Returns nothing for any other type.

    ``report`` (the sentence says a source said it, and the source is the
    kind of thing that says it):

    * ``report-attribution`` — an attribution verb (reports / reported /
      states / stated / announces / announced / describes / described,
      "according to"), matched with the source-genre words blanked first.
    * ``report-genre`` — a source-genre token from the closed list
      (conference report/paper, company report, annual report, technical
      report, press release, SEC filing, datasheet, product announcement,
      white paper, website). The genre stands in for the method token.
    * ``report-source-genre`` — the genre also comes from the SOURCE, not
      only from the minter's sentence (:func:`check_report_sources`).

    ``definition``:

    * ``definition-copula`` — a definitional copula (is/are called |
      termed | defined as | known as | named; refers to; denotes). An
      empirical result does not survive being rewritten that way.

    The hearsay, quote-verbatim and snip gates run on the passages as for
    any claim; nothing here relaxes them."""
    if artifact_type == "definition":
        if sentence and not _DEFINITION_COPULA_RE.search(sentence):
            return [
                GateViolation(
                    "definition-copula",
                    "definition without a definitional copula — the sentence "
                    "must say what a term means: 'X is called / termed / "
                    "defined as / known as / named Y', 'X refers to Y' or "
                    "'X denotes Y'. A sentence that states a result is a "
                    "claim, not a definition",
                )
            ]
        return []
    if artifact_type != "report":
        return []

    out: list[GateViolation] = []
    if sentence:
        stripped = _REPORT_GENRE_RE.sub(" ", sentence)
        if not _REPORT_ATTRIBUTION_RE.search(stripped):
            out.append(
                GateViolation(
                    "report-attribution",
                    "report without an attribution verb — a report says what "
                    "a source said: use reports / reported / states / stated "
                    "/ announces / announced / describes / described, or "
                    "'according to'",
                )
            )
        if not _REPORT_GENRE_RE.search(sentence):
            out.append(
                GateViolation(
                    "report-genre",
                    "report without a source-genre token — name what kind of "
                    "document says it (conference report/paper, company "
                    "report, annual report, technical report, press release, "
                    "SEC filing, datasheet, product announcement, white "
                    "paper, website); the genre stands in for the method "
                    "token",
                )
            )
    out += check_report_sources(store, passages)
    return out


@dataclass(frozen=True, slots=True)
class ReportSourceVerdict:
    """Check (c)'s verdict on one grounding source of a ``report``.
    ``arm`` records WHY an accepted source was accepted — ``kind:<kind>``
    (a non-paper evidence kind), ``entry_type:<crossref type or none>`` or
    ``venue:<word>`` — so an audit can count reports that rest on the venue
    arm alone; for a refused source it is ``refused``. ``detail`` is the
    refusal text (empty when accepted)."""

    ref_id: int
    accepted: bool
    arm: str
    detail: str = ""


def report_source_verdicts(
    store: Store, passages: list[dict[str, Any]]
) -> list[ReportSourceVerdict]:
    """One verdict per distinct grounding source of a ``report`` (see
    :func:`check_report_sources` for the rule). A passage whose chunk cannot
    be resolved yields no verdict; the per-passage grounding gate names it."""
    chunk_ids = [
        cid
        for cid in (integral_chunk_id(p.get("chunk_id")) for p in passages)
        if cid is not None
    ]
    if not chunk_ids:
        return []
    chunk_ref = {
        c.resolved_from or c.chunk_id: c.ref_id
        for c in ev.fetch_chunks(store, chunk_ids)
    }
    refs = store.fetch_refs_by_ids(set(chunk_ref.values())) if chunk_ref else {}
    out: list[ReportSourceVerdict] = []
    seen: set[int] = set()
    for cid in chunk_ids:
        ref = refs.get(chunk_ref[cid]) if cid in chunk_ref else None
        if ref is None or ref.id in seen:
            continue
        seen.add(ref.id)
        if ref.kind != "paper":
            out.append(ReportSourceVerdict(ref.id, True, f"kind:{ref.kind}"))
            continue
        meta = ref.meta or {}
        entry_type = meta.get("entry_type")
        if entry_type != _JOURNAL_ARTICLE:
            out.append(
                ReportSourceVerdict(ref.id, True, f"entry_type:{entry_type or 'none'}")
            )
            continue
        journal = str(meta.get("journal") or "")
        venue = proceedings_venue(journal)
        if venue is not None:
            out.append(ReportSourceVerdict(ref.id, True, f"venue:{venue}"))
            continue
        why = (
            "the journal is on the not-venue list (a journal whose name "
            "carries a venue word)"
            if venue_vetoed(journal)
            else f"journal {journal[:50]!r} is not a proceedings venue"
            if journal
            else "no journal on record"
        )
        out.append(
            ReportSourceVerdict(
                ref.id,
                False,
                "refused",
                f"report grounded in paper ref {ref.id} "
                f"({(ref.title or '')[:60]}…), which Crossref types as a "
                f"{_JOURNAL_ARTICLE} and {why} — a journal article is a "
                "finding by genre, not a report; ground the report in the "
                "reporting document itself (a proceedings/report/datasheet/"
                "filing source), or mint it as a claim with the method named",
            )
        )
    return out


def check_report_sources(
    store: Store, passages: list[dict[str, Any]]
) -> list[GateViolation]:
    """``report-source-genre``: no grounding passage of a ``report`` may sit
    in a ``paper`` whose Crossref ``meta.entry_type`` is ``journal-article``.

    The sentence's genre token is written by the minter, so "a company
    report states that X" would otherwise pass for any X. The source is the
    check that cannot be typed: a non-paper evidence kind (datasheet,
    edgar, patent, web) or a paper that Crossref types as proceedings-article /
    report / posted-content / other, or does not type at all, is
    acceptable; a journal article is a finding by genre and belongs in a
    ``claim``.

    Exception (venue rule): a ``journal-article`` whose ``meta.journal``
    names a proceedings venue
    (:func:`precis.taproot.review_like.proceedings_venue` — Symposium,
    Digest, Proceedings, Conference, Workshop, Meeting Abstracts) is
    accepted, because publishers file conference digests as
    ``journal-article`` (the SID Symposium Digest, the Canatu hubs' venue).
    The not-venue list in that module vetoes journals that merely carry a
    venue word (Proceedings of the National Academy of Sciences).
    :func:`report_source_verdicts` records which arm accepted each source
    (``entry_type:<type>`` / ``venue:<word>`` / ``kind:<kind>``);
    ``mint.approve`` freezes that onto the payload so a later audit can
    count reports resting on the venue arm alone."""
    return [
        GateViolation("report-source-genre", v.detail)
        for v in report_source_verdicts(store, passages)
        if not v.accepted
    ]


def check_primary_source(
    bundle: ev.HubBundle,
    payload: dict[str, Any],
    *,
    provenance_body: str | None = None,
) -> list[GateViolation]:
    """Acquisition gate (2026-08-16 intro-gap fix, derived 2026-08-20): a
    hub whose primary source is not in the corpus cannot be grounded in a
    *citing* paper's text — that is hearsay whatever section the chunk
    sits in, and section-path matching alone misses intros. Hanging mints
    (no passages) stay allowed: that IS the designed path while the paper
    hunt runs.

    Five arms, any one blocks — four structural, one prose:

    * **derived** (:attr:`~precis.nanopub.evidence.HubBundle.unheld_sources`)
      — an evidence paper/patent with no live body chunk is one we know of
      but do not hold, so a passage quoted from some *other* paper is
      secondhand by construction. Structural, so a reword cannot launder
      it and no writer has to remember to carry it forward.
    * **awaiting** (:attr:`~precis.nanopub.evidence.HubBundle.awaiting_sources`
      / :attr:`~precis.nanopub.evidence.HubBundle.acquiring`) — the
      acquisition-mode mint's own record: a ``DREAM:acquire`` stub bound by
      ``awaits-evidence``, or the ``STATUS:acquiring`` tag when the stub is
      gone. Written by ``put(kind='finding', wants=...)`` since migration
      0105; this gate is just the first reader. The derived arm misses it
      because ``awaits-evidence`` is deliberately not an evidence relation
      — the stub supports nothing yet — so the stub never enters
      ``bundle.sources``.
    * **declared** (:data:`~precis.nanopub.evidence.PRIMARY_UNHELD_META_KEY`
      on ``refs.meta``) — for the shapes no edge expresses: a primary known
      only by DOI/title that never got a ``refs`` row, a hub whose only
      evidence edge points at the *citing* paper (which we do hold), or a
      hub with no evidence edge at all. ``refs.meta`` survives a reword;
      ``finding_body`` does not.
    * **prose** — the harvester's "not in corpus" marker in the hub body or
      sentence, the pre-structural way of saying the same thing.
      ``provenance_body`` overrides
      :attr:`~precis.nanopub.evidence.HubBundle.body` for this arm alone,
      so :func:`precis.nanopub.mint.approve` can read the PRE-reword body
      (the retitle door replaces ``finding_body`` with the new sentence).
    * **review-source** (2026-08-27 audit — ~39/1,490 hubs) — a source we
      DO hold, but whose title marks it a review/perspective, is
      secondhand by genre (a shape the other arms can't see: derived
      fires on UNHELD sources only). Escape: the hub's own sentence
      declares a synthesis mode, making the review the primary.

    **Retiring the prose arm** needs one thing to be true: every live
    ``finding`` whose body matches
    :data:`~precis.nanopub.evidence.ACQUISITION_MARKER` carries the declared
    flag instead. ``precis nanopub backfill-unheld`` is that migration, and
    its dry run is the test — an empty listing means the regex has no
    remaining source and can go with the drop of a paragraph, since no code
    path writes the prose. **Verified empty on prod 2026-08-21**: all six
    rows are stamped, and none is ``STATUS:canonical``, so the dry run only
    became a sound test once
    :func:`~precis.nanopub.evidence.prose_marked_hubs` stopped scoping
    itself to canonical hubs (see its docstring). The arm stays for this
    release so nothing regresses mid-deploy.

    A pure-prose hub is exactly the case ``approve`` must refuse BEFORE
    rewording — see its short-circuit; once the body is rewritten the
    marker is gone for good (``replace_body_chunk`` hard-deletes). The
    structural arms need no such care."""
    if not (payload.get("passages") or []):
        return []
    out: list[GateViolation] = []
    for src in bundle.unheld_sources:
        out.append(
            GateViolation(
                "primary-source",
                f"evidence {src.kind} ref {src.ref_id} "
                f"({src.title[:60]}…, role {src.role}) has no stored text — "
                "we hold its metadata, not the paper, so this claim's "
                "primary source is not in the corpus and any passage quoted "
                "from another work is secondhand; acquire it and re-ground, "
                "or mint explicitly hanging",
            )
        )
    for src in bundle.awaiting_sources:
        out.append(
            GateViolation(
                "primary-source",
                f"hub awaits evidence from {src.kind} ref {src.ref_id} "
                f"({src.title[:60]}…) — an acquisition-mode stub with no "
                "stored text, so the paper this claim was minted against is "
                "still not in the corpus; wait for the fetch (chase grounds "
                "the claim itself once it lands), or mint explicitly hanging",
            )
        )
    if bundle.acquiring and not bundle.awaiting_sources:
        # The stub(s) are gone (soft-deleted) but the lifecycle state says
        # the claim was never grounded — chase flips STATUS:acquiring the
        # moment it is. Named separately only when no stub survives to
        # name; otherwise the loop above already says which paper.
        out.append(
            GateViolation(
                "primary-source",
                "hub is STATUS:acquiring — the acquisition-mode lifecycle "
                "says its supporting paper never landed (chase flips this to "
                "tracing on grounding), so any passage quoted from another "
                "work is secondhand; acquire the primary, or mint explicitly "
                "hanging",
            )
        )
    if bundle.primary_source_unheld:
        out.append(
            GateViolation(
                "primary-source",
                f"hub declares meta.{ev.PRIMARY_UNHELD_META_KEY} — its "
                "primary source is recorded as not in the corpus, so any "
                "grounding passage is secondhand; acquire the primary and "
                "re-ground (clear the flag with it), or mint explicitly "
                "hanging",
            )
        )
    # review-source arm — see docstring.
    if not ev.SYNTHESIS_MODE.search(bundle.sentence):
        for src in bundle.sources:
            if ev.is_review_title(src.title):
                out.append(
                    GateViolation(
                        "review-source",
                        f"evidence {src.kind} ref {src.ref_id} "
                        f"({src.title[:60]}…) is a review/perspective by "
                        "title — a passage quoted from it attributes the "
                        "finding to the survey, not the doers; re-ground in "
                        "the primary, drop the review edge, or mint "
                        "explicitly hanging",
                    )
                )
    body = bundle.body if provenance_body is None else provenance_body
    marked = ev.ACQUISITION_MARKER.search(body) or ev.ACQUISITION_MARKER.search(
        bundle.sentence
    )
    if marked:
        out.append(
            GateViolation(
                "primary-source",
                f"hub carries a needs-acquisition marker "
                f"({marked.group(0)!r}) — its primary source is "
                "explicitly not in the corpus, so any grounding passage "
                "is secondhand; acquire the primary and re-ground, or "
                "mint explicitly hanging",
            )
        )
    return out


def check_claim_sentence(
    sentence: str, *, artifact_type: str = "claim"
) -> list[GateViolation]:
    """Claim-sentence lint's blocking half (``me691969`` Phase 1) — the notation and admissibility/grammar
    lints run everywhere as advice (``lint_notation``,
    ``lint_claim_sentence`` at authoring/reword); this is the one place
    a subset of that advice becomes a hard mint gate, per
    ``_BLOCKING_LINT_CODES``.

    Deliberately severe by design, not a bug — but much less severe than
    it was, and the trend is the point. Measured over the live corpus:

    * 2026-08-19 (1,524 hubs): 21 clean (1.4%), ``no-epistemic-mode`` 1,419
    * 2026-08-29 (1,552 hubs): 903 clean (58%), ``no-epistemic-mode`` 604

    The ~800-hub swing was **the detector getting more accurate**, not the
    corpus being rewritten: ``0a255c2d`` grew the epistemic-token and
    evidence-verb vocabularies, ``fdade3d4`` stopped ``multi-assertion``
    firing on Oxford-comma noun lists (gr245400), ``c8f549ba`` scoped the
    set by artifact type. All three were false-positive fixes.

    Keep that distinction sharp: fixing a detector's false positives is
    not lowering the bar. Do **not** loosen ``_BLOCKING_LINT_CODES`` to
    make the corpus "pass" this gate — that defeats the remediation's
    whole premise. The remediation doc's Phase-3 cost argument (fix a
    hub's grammar *on demand* at approve rather than rewriting ~1,400
    sentences speculatively) was written against the 1.4% figure and is
    worth re-deciding at 42% failing, wording-only, on an unfrozen corpus
    — not re-quoting.

    Advisory-only codes (``two-denominator-solidus``, ``approx-spacing``,
    ``tilde-approximation``, every ``scope-*`` code) are intentionally
    never turned into a violation here — ``run_mint_gates`` has no
    advisory channel today (its return type is "blocking or nothing"),
    and inventing one is out of scope for this gate; they stay visible
    only via the advisory lint surfaces (authoring/reword, ``precis
    taproot lint``).

    ``artifact_type`` scopes the blocking set per
    ``_ARTIFACT_LINT_EXEMPTIONS`` — a ``hypothesis`` does not face the
    epistemic pair, because it was established by nothing yet and its mode
    lives in ``precis:testableBy`` instead. The default is ``'claim'``, the
    strict set, so a caller that forgets to pass a type fails closed.

    Never raises: an empty/missing sentence returns no violations rather
    than failing the gate (a hub with a blank title has other problems a
    schema-lint-style gate should catch, not this one)."""
    out: list[GateViolation] = []
    if not sentence:
        return out
    blocking = _BLOCKING_LINT_CODES - _ARTIFACT_LINT_EXEMPTIONS.get(
        artifact_type, frozenset()
    )
    warnings = lint_notation(sentence) + lint_claim_sentence(sentence)
    seen: set[str] = set()
    for w in warnings:
        code = w.split(":", 1)[0].strip()
        if code not in blocking or code in seen:
            continue
        seen.add(code)
        out.append(
            GateViolation(
                "claim-sentence",
                f"{w} — fix the sentence before approve; this is the "
                "publishable-standard bar (docs/backlog/"
                "nanopub-corpus-remediation.md Phase 1), not a discretionary "
                "style note",
            )
        )
    return out


def advisory_lint(
    sentence: str,
    *,
    artifact_type: str = "claim",
    source_text: str | None = None,
    source_title: str | None = None,
) -> list[str]:
    """The NON-blocking half of the sentence lints — every
    ``lint_notation`` / ``lint_claim_sentence`` warning whose code is
    advisory for ``artifact_type`` (outside the scoped
    ``_BLOCKING_LINT_CODES`` set :func:`check_claim_sentence` enforces).
    These never gate a mint; the review surface shows them as
    considerations beside a passing claim-sentence gate, so "passed" and
    "passed, but look at this" stay distinguishable. Never raises; an
    empty sentence returns ``[]``.

    ``source_text`` (gr245768, optional) threads straight to
    ``lint_claim_sentence``'s own ``source_text`` — the grounding passage
    text, when a caller has it (e.g. the review page's pre-approve dry-run,
    which has ``bundle.grounding_chunks`` in hand), sharpens
    ``all-caps-artifact`` from allowlist-only to also clearing a token that
    is genuinely capitalized in the source, and enables ``unsupported-term``
    (silent without a passage). For that rule the text must be evidence
    chunks only — never a sibling finding's prose. ``source_title`` (the
    evidence source titles) clears a term the title carries. Omitting
    either changes nothing for every other lint code."""
    if not sentence:
        return []
    blocking = _BLOCKING_LINT_CODES - _ARTIFACT_LINT_EXEMPTIONS.get(
        artifact_type, frozenset()
    )
    out: list[str] = []
    seen: set[str] = set()
    for w in lint_notation(sentence) + lint_claim_sentence(
        sentence, source_text=source_text, source_title=source_title
    ):
        code = w.split(":", 1)[0].strip()
        if code in blocking or code in seen:
            continue
        seen.add(code)
        out.append(w)
    return out


def check_contradicts(store: Store, bundle: ev.HubBundle) -> list[GateViolation]:
    """Gate #1: a hub touched by a live adjudicated ``contradicts`` edge is
    unmintable until adjudicated (source retracted, or a primary acquired
    and the claim corrected). D1 (docs/backlog/
    disputes-edge-nonblocking-disagreement.md): blocking is ANY live
    ``contradicts`` edge touching the hub, either direction and any
    counterpart kind — Part 2's adjudication blocks the pair, so a
    hub→other edge blocks exactly like an other→hub one; the former
    ``EVIDENCE_SRC_KINDS`` filter is not a blocking-policy knob
    post-split. Reads :func:`~precis.nanopub.evidence.live_contradicts`
    directly (SQL-cheap), never ``bundle.contradicts`` (the narrower,
    inbound-paper-evidence-only shape :class:`~precis.nanopub.evidence.
    HubBundle` still carries for the graph render). A ``disputes`` edge
    never reaches this gate — it is a non-blocking open question by
    construction, so it produces zero violations here regardless of who
    filed it or which claim it touches. Worst-of: one contradicted member
    atom blocks a composite (fi189542 is the precedent case)."""
    out: list[GateViolation] = []
    for edge in ev.live_contradicts(store, bundle.hub_ref_id):
        out.append(
            GateViolation(
                "contradicts",
                f"live contradicts edge {edge.direction} {edge.kind} "
                f"{edge.ref_id} ({edge.title[:60]}…) stands — an adjudicated "
                "contradiction is visible internally, unpublishable "
                "externally; resolved only through adjudication (Part 2), "
                "never by edit",
            )
        )
    for atom_id, _sentence in bundle.conjunct_atoms:
        for edge in ev.live_contradicts(store, atom_id):
            out.append(
                GateViolation(
                    "contradicts",
                    f"conjunct atom fi{atom_id} carries a live contradicts "
                    f"edge {edge.direction} {edge.kind} {edge.ref_id} — "
                    "worst-of blocks the composite",
                )
            )
    return out


def frozen_computed_pins(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The approve-time computed pin set frozen into ``payload['computed']``
    (:func:`precis.nanopub.mint.approve`), or ``None`` for a payload frozen
    before the pin set existed — the gate then falls back to the live
    edges."""
    pins = payload.get("computed")
    if not isinstance(pins, list):
        return None
    return [p for p in pins if isinstance(p, dict)]


def check_computed(
    bundle: ev.HubBundle,
    *,
    frozen_pins: list[dict[str, Any]] | None = None,
    source_contracts: list[dict[str, Any]] | None = None,
) -> list[GateViolation]:
    """Computed-evidence standing gate: a ``pathway`` evidence edge
    (:attr:`~precis.nanopub.evidence.HubBundle.computed`) refuses mint
    when it no longer stands, exactly the content-key pin's designed
    behavior (a claim pinned to ``(pathway_ref_id, content_key)``
    breaks visibly when its evidence is invalidated, and the publish
    boundary is where breaking must refuse, not merely render).

    Three arms, one per edge:

    * ``computed-pin`` — the edge carries no ``content_key`` (not written
      through ``attach_evidence``'s pathway door). A citation that cannot
      be re-checked against the pathway's current key is silently wrong
      by construction; re-attach through the door to pin it.
    * ``computed-stale`` — :attr:`~precis.taproot.seniority.ComputedEdge.
      stale_reason` is set: the pathway was superseded (names the
      successor) or its own ``meta.content_key`` moved off the pin.
      Re-attach the superseding pathway, never sign revoked evidence.
    * ``computed-mismatch`` — :attr:`~precis.taproot.seniority.
      ComputedEdge.mismatch_reason` is set: the edge's stored
      ``claimed_barrier``/``claimed_barrier_std`` no longer matches the
      pathway's CURRENT ``graph.links`` numbers (the read-time half of
      :func:`precis.taproot.hub.pathway_barrier_mismatch` — the compute
      analogue of the verbatim-quote gate, re-run here so a number that
      drifted post-attach cannot mint).

    ``source_contracts`` (:mod:`precis.computed_sources` contracts a
    payload carries — computed measure rows cited by the draft): on the
    live payload each contract must at least be well-formed
    (``computed-pin`` naming the field); on a frozen payload each must
    still be covered by the frozen pin set
    (:func:`precis.computed_sources.check_frozen_pins`) — a contract whose
    pathway pin the approved artifact never froze names evidence the
    claim was not approved over.

    Reads the live ``bundle.computed`` — ``stale_reason`` /
    ``mismatch_reason`` are already re-derived against the pathway's
    current ``meta`` at read time, so the same check is correct at
    approve and on a legacy payload at sign.

    ``frozen_pins`` (Reto 2026-10-16, ruling 3a): approve freezes the
    standing edges' pins into the payload, and sign checks that frozen set
    instead of the live edges — a later recompute or supersession does not
    change an approved claim's evidence (the artifact cites the frozen
    content-keyed URN, which stays verifiable). The frozen arm only
    refuses a pin that lacks its keys or tier (a hand-edited payload)."""
    out: list[GateViolation] = []
    contracts = source_contracts if isinstance(source_contracts, list) else None
    if frozen_pins is not None:
        for pin in frozen_pins:
            missing = [
                k
                for k in ("content_key", "provenance_key", "evidence_tier")
                if not isinstance(pin.get(k), str) or not pin.get(k)
            ]
            if missing:
                out.append(
                    GateViolation(
                        "computed-pin",
                        f"frozen computed pin for pathway ref "
                        f"{pin.get('pathway_ref_id')} lacks {', '.join(missing)} "
                        "— reopen and re-approve to re-freeze the pin set",
                    )
                )
        for i, contract in enumerate(contracts or []):
            for issue in computed_sources.check_frozen_pins(contract, frozen_pins):
                out.append(
                    GateViolation(
                        "computed-pin",
                        f"computed source contract [{i}] ({issue.kind}): "
                        f"{issue.message}",
                    )
                )
        return out
    for i, contract in enumerate(contracts or []):
        for problem in computed_sources.validate_contract(contract):
            out.append(
                GateViolation(
                    "computed-pin",
                    f"computed source contract [{i}]: {problem} — a computed "
                    "citation that cannot be re-checked is not citable; "
                    "re-derive it with build_pathway_source / "
                    "build_external_source",
                )
            )
    for edge in bundle.computed:
        handle = handle_registry.try_format("pathway", edge.pathway_ref_id) or (
            f"pathway ref {edge.pathway_ref_id}"
        )
        if edge.content_key is None:
            out.append(
                GateViolation(
                    "computed-pin",
                    f"computed edge from {handle} pins no content_key — a "
                    "pathway citation that cannot be re-checked is not "
                    "citable; re-attach through attach_evidence so the edge "
                    "pins (pathway_ref_id, content_key)",
                )
            )
        elif edge.provenance_key is None:
            out.append(
                GateViolation(
                    "computed-pin",
                    f"computed evidence {handle} has no current content_key "
                    "(pathway missing or never keyed) — nothing to cite as "
                    "urn:precis:pathway:<key>; detach it or attach a keyed "
                    "pathway",
                )
            )
        if edge.stale_reason:
            out.append(
                GateViolation(
                    "computed-stale",
                    f"computed evidence {handle} ({edge.title[:60]}…) is "
                    f"stale: {edge.stale_reason} — the cited compute no "
                    "longer stands; re-attach the superseding pathway "
                    "before minting (a superseded content key is revoked "
                    "evidence, never signed)",
                )
            )
        if edge.mismatch_reason:
            out.append(
                GateViolation(
                    "computed-mismatch",
                    f"computed evidence {handle}: {edge.mismatch_reason} — "
                    "re-state the claim's barrier or attach the pathway "
                    "that actually computed it",
                )
            )
    return out


def check_definition_only_evidence(bundle: ev.HubBundle) -> list[GateViolation]:
    """One ``definition-only-evidence`` violation per evidence edge the
    shared predicate (:func:`precis.taproot.eligibility.evidence_use`)
    refused for definition-only grounding."""
    out: list[GateViolation] = []
    for edge in bundle.ineligible_evidence:
        if edge.rule != eligibility.RULE_DEFINITION_ONLY:
            continue
        handle = handle_registry.try_format(edge.src_kind, edge.src_ref_id) or (
            f"ref {edge.src_ref_id}"
        )
        out.append(
            GateViolation(
                "definition-only-evidence",
                eligibility.definition_only_message(
                    f"{edge.relation} edge from {handle}"
                ),
            )
        )
    return out


def integral_chunk_id(value: Any) -> int | None:
    """The reviewer-submitted ``chunk_id`` as an ``int``, or ``None`` when
    it is not an integral value — an ``int`` (never a ``bool``) or a
    string of digits. A JSON float (``12.0``) is refused even though
    ``int(12.0)`` works: the approved payload is frozen verbatim into
    ``nanopub_publish.grounding`` and read back as a chunk identifier."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _check_frozen_web_passage(
    store: Store, label: str, passage: dict[str, Any]
) -> list[GateViolation] | None:
    """The post-approve check of a web passage whose chunk is gone, or
    ``None`` when the passage is not such a passage (the caller then refuses
    as usual). Recognised only by what approve froze from the ref's own
    record: a ``source_ref_id`` that still names a live ``web`` ref, a
    ``content_sha256`` and the matching ``urn:sha256`` ``source_uri``. The
    chunk text is unavailable (a changed page replaced it), so what is
    checked is the frozen quote and sha: a non-empty quote with no citation
    marker, a snip that still honours the contract, and the sha/source_uri
    agreement. The verbatim and unique-snip checks passed at approve against
    the text as it was quoted; the drift notice says the page changed."""
    sha = passage.get("content_sha256")
    ref_id = passage.get("source_ref_id")
    if (
        not isinstance(sha, str)
        or not sha
        or isinstance(ref_id, bool)
        or not isinstance(ref_id, int)
    ):
        return None
    ref = store.fetch_refs_by_ids([ref_id]).get(ref_id)
    if ref is None or ref.kind != "web":
        return None
    out: list[GateViolation] = []
    if passage.get("source_uri") != f"urn:sha256:{sha}":
        out.append(
            GateViolation(
                "grounding",
                f"{label}: frozen web passage's source_uri does not match its "
                "frozen content_sha256",
            )
        )
    quote = str(passage.get("quote") or "")
    if not quote:
        out.append(GateViolation("grounding", f"{label}: empty quote"))
    markers = ev.citation_markers(quote)
    if markers:
        out.append(
            GateViolation(
                "primary-source",
                f"{label}: quote carries citation marker(s) "
                f"{', '.join(repr(m) for m in markers[:3])}",
            )
        )
    snip = str(passage.get("snip") or "")
    if not sniplib.is_valid_snip(snip):
        out.append(
            GateViolation("snip", f"{label}: snip {snip!r} violates the contract")
        )
    return out


def _check_passage(
    store: Store, index: int, passage: dict[str, Any], *, frozen: bool = False
) -> list[GateViolation]:
    out: list[GateViolation] = []
    label = f"passage {index}"
    quote = str(passage.get("quote") or "")
    snip = str(passage.get("snip") or "")
    raw_chunk_id = passage.get("chunk_id")
    doi = passage.get("doi")
    sha = passage.get("pdf_sha256")

    # The source's kind comes from the chunk's own ref, never from the
    # reviewer-editable payload — it decides which identifier the passage
    # must carry (a DOI, an SEC accession, or none yet).
    chunk: ev.ChunkInfo | None = None
    chunk_id = integral_chunk_id(raw_chunk_id)
    if chunk_id is not None:
        chunks = ev.fetch_chunks(store, [chunk_id])
        chunk = chunks[0] if chunks else None
    if frozen and chunk is None and chunk_id is not None:
        tolerated = _check_frozen_web_passage(store, label, passage)
        if tolerated is not None:
            return tolerated
    ref = store.fetch_refs_by_ids([chunk.ref_id]).get(chunk.ref_id) if chunk else None
    kind = ref.kind if ref is not None else "paper"

    if ref is not None and kind == "paper":
        meta = ref.meta or {}
        reason = ""
        if is_known_placeholder_title(ref.title or ""):
            reason = "has a placeholder title"
        elif meta.get("registry_title_mismatch"):
            reason = "is flagged for a registry title mismatch"
        elif meta.get("title_body_mismatch"):
            reason = "is flagged for a title/body mismatch"
        else:
            tags = store.tags_for(ref.id)
            if Tag.open("title-body-mismatch") in tags:
                reason = "is flagged for a title/body mismatch"
            elif Tag.open("paper-meta:title-mismatch") in tags:
                reason = "is flagged for a registry title mismatch"
        if reason:
            out.append(
                GateViolation(
                    "source-identity",
                    f"{label}: pa{ref.id} {reason}; verify and repair the source "
                    "before minting",
                )
            )

    if kind == "datasheet":
        if ref is None or ev.datasheet_sha(store, ref.id) is None:
            out.append(
                GateViolation(
                    "grounding",
                    f"{label}: datasheet has no single pdf_sha256 — it is "
                    "cited as urn:sha256 of its ingested PDF, so it needs "
                    "exactly one",
                )
            )
    elif kind == "web":
        if ref is None or (
            ev.web_content_sha(store, ref.id)[0] is None
            # post-approve, the sha frozen at approve stands in
            and not (frozen and passage.get("content_sha256"))
        ):
            out.append(
                GateViolation(
                    "grounding",
                    f"{label}: web page has no content_sha256 on record — it "
                    "is cited as urn:sha256 of the fetched page, so re-fetch "
                    'it (get {"path": "web/get", "id": "<url>", "mode": "refresh"}) to '
                    "record a sha, then re-submit",
                )
            )
        sha256_pin = passage.get("content_sha256")
        if (
            isinstance(sha256_pin, str)
            and sha256_pin
            and passage.get("source_uri") is not None
            and passage.get("source_uri") != f"urn:sha256:{sha256_pin}"
        ):
            out.append(
                GateViolation(
                    "grounding",
                    f"{label}: web passage's source_uri does not match its "
                    "content_sha256",
                )
            )
    elif kind == "edgar":
        if ev.source_anchor(kind, ref.slug if ref else None, None).source_uri is None:
            out.append(
                GateViolation(
                    "grounding",
                    f"{label}: edgar source has no parseable SEC accession "
                    f"(ref slug {ref.slug if ref else None!r}) — the "
                    "accession number is its published identifier",
                )
            )
    elif not doi:
        out.append(
            GateViolation(
                "grounding",
                f"{label}: no DOI — provenance content "
                "is DOI + quote + snip (patent grounding is an "
                "open item)",
            )
        )
    elif ref is not None and ev.ref_doi(store, ref) is None:
        # A DOI-gated source (paper, patent) is cited by the DOI on the
        # ref's own record — approve freezes that value over whatever the
        # reviewer-editable payload carried — so a source with none on
        # record cannot publish under a hand-typed DOI.
        out.append(
            GateViolation(
                "grounding",
                f"{label}: {kind} ref {ref.id} has no DOI on record — a DOI "
                "typed into the payload cannot be verified; backfill the "
                "ref's DOI first",
            )
        )

    if raw_chunk_id is not None and chunk_id is None:
        out.append(
            GateViolation(
                "grounding",
                f"{label}: chunk_id {raw_chunk_id!r} is not an integral "
                "chunk id — pass the pc<N> number as an integer",
            )
        )
        return out
    if chunk is None:
        out.append(
            GateViolation(
                "grounding",
                f"{label}: grounding chunk {chunk_id!r} not found — cannot "
                "validate the quote against stored text",
            )
        )
        return out

    # Hearsay gate (resolved 2026-08-15): cite the doers, not a
    # references list / related-work / background recap.
    if chunk.is_hearsay_section:
        out.append(
            GateViolation(
                "primary-source",
                f"{label}: grounded in a "
                f"{' / '.join(chunk.section_path) or 'references'} chunk — "
                "secondhand grounding is invalid even when the quote checks "
                "out; hunt the paper that DID the work (the claim may stay "
                "hanging meanwhile)",
            )
        )

    # Citation-marker hearsay gate (2026-08-16 intro-gap fix): a quote
    # that itself carries a citation marker attributes its fact to
    # another work — hearsay whatever section it sits in. If the fact is
    # this paper's own result, trim the quote to the bare assertion.
    markers = ev.citation_markers(quote)
    if markers:
        out.append(
            GateViolation(
                "primary-source",
                f"{label}: quote carries citation marker(s) "
                f"{', '.join(repr(m) for m in markers[:3])} — the quoted "
                "sentence attributes its fact to another work; if it is "
                "this paper's own result, trim the quote to the assertion "
                "itself, otherwise hunt the cited primary",
            )
        )

    # 3 — quote verbatim-containment.
    if not quote:
        out.append(GateViolation("grounding", f"{label}: empty quote"))
    elif not (
        sniplib.contains_verbatim(quote, chunk.text)
        # frozen: a payload approved under the pre-fold rule still passes
        or (frozen and sniplib.contains_verbatim(quote, chunk.text, legacy=True))
    ):
        # Name the first differing span (gr530995): a bare refusal hid
        # that a lone '*' was the whole difference — the message showed
        # only the H<sub>2</sub>/H₂ rendering and hid the cause.
        divergence = sniplib.first_divergence(quote, chunk.text)
        out.append(
            GateViolation(
                "quote-verbatim",
                f"{label}: quote is not verbatim in chunk pc{chunk.chunk_id} "
                "(compared on extraction-normalized text) — a paraphrase "
                "cannot be signed as a quotation; edit the quote to match "
                "the chunk text exactly, or ground a different chunk"
                + (f"; first differing span: {divergence}" if divergence else ""),
            )
        )

    # 4 — snip validity + unique-within-paper, on the canonical (markup-
    # folded, token-joined) snip; a frozen payload passes on old OR new.
    canon = sniplib.canonical_snip(snip)
    if not sniplib.is_valid_snip(canon) and not (
        frozen and sniplib.is_valid_snip(snip)
    ):
        out.append(
            GateViolation(
                "snip",
                f"{label}: snip {snip!r} violates the contract (lowercase "
                "ASCII letters/digits/hyphens tokens, single-spaced)",
            )
        )
    else:
        haystacks = [c.text for c in ev.paper_body_chunks(store, chunk.ref_id)]
        matches = sniplib.count_matches(canon, haystacks) if canon else 0
        if matches != 1 and frozen and sniplib.is_valid_snip(snip):
            matches_old = sniplib.count_matches(snip, haystacks, legacy=True)
            if matches_old == 1:
                matches = 1
        if matches != 1:
            out.append(
                GateViolation(
                    "snip",
                    f"{label}: snip matches {matches}× in the paper's stored "
                    "chunk text — must locate the passage uniquely "
                    "(no unique match → mint fails)",
                )
            )

    # 8 — ingested-chunk / pdf_sha256 gate.
    shas = ev.pdf_sha_rows(store, chunk.ref_id)
    if kind == "web":
        # A page has no PDF copy; its pin is the content sha checked above.
        pass
    elif kind == "edgar":
        # An HTML filing has no PDF copy to pin: zero shas is the norm and
        # the sha triple is simply omitted; a pinned value we cannot
        # verify, or an ambiguous pair, still fails.
        if len(shas) > 1 or (sha and not shas):
            out.append(
                GateViolation(
                    "pdf-sha",
                    f"{label}: edgar ref {chunk.ref_id} has {len(shas)} "
                    "pdf_sha256 rows — a filing carries none (omit the "
                    "passage's pdf_sha256) or exactly one that the passage "
                    "pins",
                )
            )
        elif sha and sha != shas[0]:
            out.append(
                GateViolation(
                    "pdf-sha",
                    f"{label}: passage pins sha {str(sha)[:12]}… but the "
                    f"ref's identifier row says {shas[0][:12]}…",
                )
            )
    elif len(shas) != 1:
        out.append(
            GateViolation(
                "pdf-sha",
                f"{label}: ref {chunk.ref_id} has {len(shas)} pdf_sha256 "
                "rows — mint needs exactly one to pin the quoted copy "
                "(me694385)",
            )
        )
    elif sha and sha != shas[0]:
        out.append(
            GateViolation(
                "pdf-sha",
                f"{label}: passage pins sha {str(sha)[:12]}… but the ref's "
                f"identifier row says {shas[0][:12]}…",
            )
        )
    return out


def check_mint_order(store: Store, bundle: ev.HubBundle) -> list[GateViolation]:
    """Gate #15: a composite mints only after every conjunct atom carries
    a signed artifact (its trusty URI is what the composite's provenance
    hash-chains to)."""
    out: list[GateViolation] = []
    for atom_id, sentence in bundle.conjunct_atoms:
        row = store.nanopub_publish_row(atom_id)
        if (
            row is None
            or row.trusty_uri is None
            or row.state
            not in (
                "signed",
                "anchored",
                "publishing",
                "published",
            )
        ):
            out.append(
                GateViolation(
                    "mint-order",
                    f"conjunct atom fi{atom_id} ({sentence[:50]}…) has no "
                    "signed artifact yet — atoms mint before composites "
                    "(topo order)",
                )
            )
    return out


def check_drift(live_title: str, frozen_sha: str | None) -> GateViolation | None:
    """Gate #14: recompute ``claim_sha`` from the live ``finding.title``
    and compare to the publish row's frozen sha. A mismatch means the hub
    drifted from what was approved — pre-publication that is a re-review
    (reopen), post-publication the supersede trigger."""
    from precis.taproot.canon import claim_sha

    if frozen_sha is None:
        return None
    if claim_sha(live_title.strip()) == frozen_sha:
        return None
    return GateViolation(
        "drift",
        "hub title drifted from the approved string — the approved text is "
        "frozen at review; re-approve (pre-publication) or supersede "
        "(post-publication), never silently re-sign",
    )
