"""Offline unit tests for Taproot Phase 1 (``precis.taproot.canon`` +
``precis.taproot.eval_canon``).

Every LLM call is mocked (``canon.route`` monkeypatched, or an injected
stub function) — no live model, no DB. The live-model eval harness itself
(``dedup_judge`` run over the real fixture) is a separate, gated test — see
``tests/test_taproot_eval_canon.py``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from precis.taproot import canon
from precis.taproot.canon import (
    CanonicalClaim,
    ClaimExtraction,
    ExtractionUnavailable,
    MergeCandidate,
    NotClaim,
    Placement,
    Verdict,
    dedup_judge,
    extract_claim,
    extract_claim_strict,
    extract_claim_strict_big,
    merge_confirm,
    place,
)
from precis.taproot.eval_canon import (
    ExtractionReport,
    Report,
    collapse_label,
    eval_canonicalization,
    eval_extraction,
)
from precis.utils.llm.router import LlmRequest, Tier


def _result(
    *,
    data: dict[str, Any] | None = None,
    text: str = "",
    error: str | None = None,
    stop_reason: str | None = None,
    rung_transport: Any = "claude_p",
    model: str = "stub-model",
) -> Any:
    """A stand-in carrying the ``LlmResult`` fields the call sites read —
    ``rung_transport``/``model`` included so ``dedup_judge`` can stamp the
    judging rung (gr639347)."""
    return SimpleNamespace(
        text=text,
        data=data,
        error=error,
        stop_reason=stop_reason,
        rung_transport=rung_transport,
        model=model,
    )


def _verdict(v: canon.Verdict3, confidence: float, rationale: str = "") -> Verdict:
    return Verdict(verdict=v, confidence=confidence, rationale=rationale)


# ── extract_claim — NO-CLAIM detection ──────────────────────────────────


def test_extract_claim_returns_single_atom_on_a_real_assertion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model that emits exactly one claim in the ``claims[]`` list, no
    composite, no rejects -> one atom, no composite (already-atomic)."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claims": [
                    {
                        "claim": "Pd/C catalyzes Suzuki coupling at RT with mild base",
                        "method": "Suzuki coupling",
                        "regime": "RT",
                    }
                ],
                "composite": None,
                "not_claims": [],
            }
        ),
    )
    result = extract_claim("Pd/C catalyzes Suzuki coupling at room temperature...")
    assert result == ClaimExtraction(
        atoms=(
            CanonicalClaim(
                sentence="Pd/C catalyzes Suzuki coupling at RT with mild base",
                scope={"method": "Suzuki coupling", "regime": "RT"},
            ),
        ),
        composite=None,
        not_claims=(),
    )
    assert not result.is_empty


def test_extract_claim_splits_a_bundled_passage_into_multiple_atoms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The carbon-nanomaterials worked example
    (docs/backlog/taproot-atomic-claims.md §Worked example): several
    groundable atoms + rejected conjuncts + a surviving composite."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claims": [
                    {
                        "claim": "Carbon nanomaterials exhibit tunable mechanical characteristics."
                    },
                    {
                        "claim": "Carbon nanomaterials exhibit tunable optoelectronic characteristics."
                    },
                ],
                "composite": (
                    "Carbon nanomaterials have exceptional mechanical, "
                    "optoelectronic, and physicochemical characteristics and "
                    "tunability that enable next-generation technologies, "
                    "particularly in advanced electronics."
                ),
                "not_claims": [
                    {
                        "text": "enable next-generation technologies",
                        "reason": "forward-looking",
                    },
                    {
                        "text": "exceptional",
                        "reason": "comparative with no stated comparator",
                    },
                ],
            }
        ),
    )
    result = extract_claim("Carbon nanomaterials have exceptional mechanical...")
    assert len(result.atoms) == 2
    assert result.composite is not None
    assert result.composite.sentence.startswith("Carbon nanomaterials have")
    assert result.not_claims == (
        NotClaim(text="enable next-generation technologies", reason="forward-looking"),
        NotClaim(text="exceptional", reason="comparative with no stated comparator"),
    )
    assert not result.is_empty


def test_extract_claim_folds_a_degenerate_single_atom_composite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model that returns a composite bundling a LONE atom with nothing
    rejected is folded to just the atom — never mint a degenerate
    1-conjunct bundle (the invariant's second bullet)."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claims": [
                    {"claim": "Graphene exhibits a tensile strength of ~130 GPa."}
                ],
                "composite": "Graphene exhibits a tensile strength of ~130 GPa.",
                "not_claims": [],
            }
        ),
    )
    result = extract_claim("Graphene has extraordinary tensile strength...")
    assert result.composite is None
    assert len(result.atoms) == 1


def test_extract_claim_keeps_composite_for_a_lone_atom_with_a_reject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lone surviving atom PLUS a rejected conjunct still keeps the
    composite — decomposition did something real (something was dropped
    from the bundle), even though only one atom survived."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claims": [
                    {"claim": "The catalyst achieves a TOF of 450 h⁻¹ at 80°C."}
                ],
                "composite": "The catalyst shows superior activity and a TOF of 450 h⁻¹ at 80°C.",
                "not_claims": [
                    {
                        "text": "shows superior activity",
                        "reason": "comparative w/o comparator",
                    }
                ],
            }
        ),
    )
    result = extract_claim("The catalyst shows superior activity...")
    assert len(result.atoms) == 1
    assert result.composite is not None
    assert len(result.not_claims) == 1


def test_extract_claim_returns_empty_extraction_on_pure_pointer_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A "See [12]" / Related-Work chunk -> the model returns an empty
    ``claims`` list -> NO-CLAIM (taproot.md Axis A stage 0'), an empty
    extraction rather than ``None``."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(data={"claims": [], "composite": None, "not_claims": []}),
    )
    result = extract_claim("As shown in prior work [12], ...")
    assert result.is_empty
    assert result == ClaimExtraction(atoms=(), composite=None, not_claims=())


def test_extract_claim_no_claim_still_records_not_claims_for_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every conjunct rejected -> zero atoms (still NO-CLAIM/empty) but the
    rejects are kept for the composite hub's audit memo (step 8)."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claims": [],
                "composite": None,
                "not_claims": [
                    {
                        "text": "will likely enable superior performance",
                        "reason": "forward-looking",
                    }
                ],
            }
        ),
    )
    result = extract_claim("This approach will likely enable superior performance...")
    assert result.is_empty  # atoms=(), composite=None per the NO-CLAIM invariant
    assert result.not_claims == (
        NotClaim(
            text="will likely enable superior performance", reason="forward-looking"
        ),
    )


def test_extract_claim_tolerates_legacy_single_object_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SMALL-tier model regressing to the old ``{"claim": ...}``
    single-object shape degrades to one atom, no composite/not_claims —
    same fail-safe posture, never a dropped claim on a format regression."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claim": "Pd/C catalyzes Suzuki coupling at RT with mild base",
                "method": "Suzuki coupling",
            }
        ),
    )
    result = extract_claim("Pd/C catalyzes Suzuki coupling at room temperature...")
    assert result == ClaimExtraction(
        atoms=(
            CanonicalClaim(
                sentence="Pd/C catalyzes Suzuki coupling at RT with mild base",
                scope={"method": "Suzuki coupling"},
            ),
        ),
        composite=None,
        not_claims=(),
    )


def test_extract_claim_legacy_shape_null_claim_is_empty_extraction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canon, "route", lambda req: _result(data={"claim": None}))
    result = extract_claim("As shown in prior work [12], ...")
    assert result.is_empty


def test_extract_claim_returns_empty_extraction_on_dispatch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canon, "route", lambda req: _result(error="transport down"))
    result = extract_claim("some passage")
    assert result.is_empty
    assert result == ClaimExtraction(atoms=(), composite=None, not_claims=())


def test_extract_claim_strict_raises_on_dispatch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The strict variant surfaces infra failure as an exception rather
    than degrading to a silent NO-CLAIM — the maple-incident guard."""
    monkeypatch.setattr(canon, "route", lambda req: _result(error="ECONNREFUSED"))
    with pytest.raises(ExtractionUnavailable, match="ECONNREFUSED"):
        extract_claim_strict("some passage")


#: A reply cut off at the old 220-token cap (reviews/graph-memory-consumers.md
#: §2): the outer object never closes, so the router's last-complete-object
#: parse hands back the final finished claim ITEM, not the payload.
_TRUNCATED_TEXT = (
    '{"assertions": ["a", "b", "c"], "claims": ['
    '{"claim": "DFT shows the first atom holds.", "material": "graphene"}, '
    '{"claim": "DFT shows the second atom holds.", "material": "graphene"}, '
    '{"claim": "DFT shows the third'
)
_LAST_ITEM = {"claim": "DFT shows the second atom holds.", "material": "graphene"}


@pytest.mark.parametrize(
    "extract",
    [
        extract_claim,
        extract_claim_strict,
        extract_claim_strict_big,
        canon.extract_claim_strict_medium,
    ],
)
@pytest.mark.parametrize("stop_reason", ["max_tokens", "length", "stop", None])
def test_extract_retries_token_stops_but_not_complete_replies(
    monkeypatch: pytest.MonkeyPatch,
    extract: Callable[[str], ClaimExtraction],
    stop_reason: str | None,
) -> None:
    """A parseable single atom with a cap stop is still an incomplete verdict."""
    seen: list[LlmRequest] = []
    payload = {"claims": [dict(_LAST_ITEM)]}
    complete = {"claims": [dict(_LAST_ITEM), {"claim": "DFT shows another atom."}]}

    def fake(req: LlmRequest) -> Any:
        seen.append(req)
        data = payload if len(seen) == 1 else complete
        return _result(
            data=data,
            text=json.dumps(data),
            stop_reason=stop_reason if len(seen) == 1 else "stop",
        )

    monkeypatch.setattr(canon, "route", fake)
    result = extract("some passage")
    if stop_reason in {"max_tokens", "length"}:
        assert len(result.atoms) == 2
        assert [req.max_tokens for req in seen] == [1536, 3072]
        assert seen[0].prompt == seen[1].prompt
        assert seen[0].source == seen[1].source
        assert seen[0].tier == seen[1].tier
        assert seen[0].timeout_s == seen[1].timeout_s
    else:
        assert len(result.atoms) == 1
        assert [req.max_tokens for req in seen] == [1536]


@pytest.mark.parametrize(
    "extract",
    [extract_claim_strict, extract_claim_strict_big, canon.extract_claim_strict_medium],
)
def test_extract_repeated_token_stop_is_bounded_and_raises(
    monkeypatch: pytest.MonkeyPatch, extract: Callable[[str], ClaimExtraction]
) -> None:
    seen: list[int | None] = []

    def fake(req: LlmRequest) -> Any:
        seen.append(req.max_tokens)
        return _result(data=dict(_LAST_ITEM), stop_reason="max_tokens")

    monkeypatch.setattr(canon, "route", fake)
    with pytest.raises(ExtractionUnavailable, match="stop_reason=max_tokens"):
        extract("some passage")
    assert seen == [1536, 3072]


def test_extract_lenient_repeated_token_stop_never_accepts_an_atom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int | None] = []

    def fake(req: LlmRequest) -> Any:
        seen.append(req.max_tokens)
        return _result(data=dict(_LAST_ITEM), stop_reason="length")

    monkeypatch.setattr(canon, "route", fake)
    assert extract_claim("some passage").is_empty
    assert seen == [1536, 3072]


@pytest.mark.parametrize("empty", [False, True])
def test_extract_retries_structural_and_empty_capped_replies(
    monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    seen: list[int | None] = []

    def fake(req: LlmRequest) -> Any:
        seen.append(req.max_tokens)
        if len(seen) == 1:
            if empty:
                return _result(error="empty completion", stop_reason="length")
            return _result(data=dict(_LAST_ITEM), text=_TRUNCATED_TEXT)
        return _result(data={"claims": [dict(_LAST_ITEM)]}, stop_reason="stop")

    monkeypatch.setattr(canon, "route", fake)
    assert len(extract_claim_strict("some passage").atoms) == 1
    assert seen == [1536, 3072]


def test_extract_claim_strict_refuses_a_truncated_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cut-off reply must not become a silent single-atom extraction:
    the strict path raises the retryable infra error."""
    monkeypatch.setattr(
        canon, "route", lambda req: _result(data=dict(_LAST_ITEM), text=_TRUNCATED_TEXT)
    )
    with pytest.raises(ExtractionUnavailable, match="cut off"):
        extract_claim_strict("some passage")


def test_extract_claim_degrades_a_truncated_reply_to_empty_not_one_atom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        canon, "route", lambda req: _result(data=dict(_LAST_ITEM), text=_TRUNCATED_TEXT)
    )
    assert extract_claim("some passage").is_empty


@pytest.mark.parametrize("data", [None, {"text": "b"}])
def test_extract_claim_strict_refuses_a_reply_cut_inside_assertions(
    monkeypatch: pytest.MonkeyPatch, data: dict[str, Any] | None
) -> None:
    """``assertions`` precedes ``claims`` in the schema, so a cut there never
    reaches the text ``"claims"``; the router hands back the last complete
    assertion item or nothing. The opened-never-closed arm catches both."""
    text = '```json\n{"assertions": [{"text": "a"}, {"text": "b"}, {"text": "c'
    monkeypatch.setattr(canon, "route", lambda req: _result(data=data, text=text))
    with pytest.raises(ExtractionUnavailable, match="cut off"):
        extract_claim_strict("some passage")


def test_extract_claim_truncation_warning_names_its_origin(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        canon, "route", lambda req: _result(data=dict(_LAST_ITEM), text=_TRUNCATED_TEXT)
    )
    with caplog.at_level("WARNING", logger=canon.log.name):
        assert extract_claim("some passage", origin="dc4242").is_empty
    assert "origin=dc4242" in caplog.text


def test_extract_claim_trailing_prose_after_a_whole_object_is_not_a_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole-text parse fails on prose holding a stray brace, but the
    router found the complete top-level object: not truncated."""
    payload = {
        "claims": [{"claim": "DFT shows the atom holds.", "material": "graphene"}]
    }
    text = json.dumps(payload) + "\nNote: {see above}"
    monkeypatch.setattr(canon, "route", lambda req: _result(data=payload, text=text))
    assert len(extract_claim_strict("some passage").atoms) == 1


def test_extract_claim_reply_cut_after_claims_closed_is_still_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cut inside not_claims: the last complete object is a not_claim item,
    so even a closed ``claims`` array would be lost without the guard."""
    text = (
        '{"claims": [{"claim": "DFT shows the atom holds."}], '
        '"not_claims": [{"text": "x", "reason": "vague"}, {"text": "y'
    )
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(data={"text": "x", "reason": "vague"}, text=text),
    )
    with pytest.raises(ExtractionUnavailable, match="cut off"):
        extract_claim_strict("some passage")


def test_extract_claim_passes_an_explicit_completion_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []

    def fake(req: Any) -> Any:
        seen.append(req)
        return _result(data={"claims": [{"claim": "DFT shows the atom holds."}]})

    monkeypatch.setattr(canon, "route", fake)
    extract_claim_strict("some passage")
    assert seen[0].max_tokens == canon._EXTRACT_MAX_TOKENS


def test_strict_small_extract_outlasts_the_local_judge_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A strict SMALL extract carries its own ceiling, so a cold local model
    is not cut at the router's 30 s judge cap; the non-strict path and the
    BIG tier keep the router default."""
    seen: list[Any] = []

    def fake(req: Any) -> Any:
        seen.append(req)
        return _result(data={"claims": [{"claim": "DFT shows the atom holds."}]})

    monkeypatch.setattr(canon, "route", fake)
    extract_claim_strict("some passage")
    extract_claim("some passage")
    canon.extract_claim_strict_big("some passage")
    assert [r.timeout_s for r in seen] == [
        canon._SMALL_STRICT_EXTRACT_TIMEOUT_S,
        None,
        None,
    ]
    assert canon._SMALL_STRICT_EXTRACT_TIMEOUT_S > 30


def test_extract_claim_still_degrades_to_empty_on_the_same_dispatch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The non-strict variant's fail-safe posture is unchanged by the
    strict sibling's existence — same dispatch error, still empty."""
    monkeypatch.setattr(canon, "route", lambda req: _result(error="ECONNREFUSED"))
    result = extract_claim("some passage")
    assert result.is_empty


def test_extract_claim_strict_returns_same_extraction_as_extract_claim_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a successful dispatch, the strict variant parses identically to
    the plain one — the only behavioral difference is on ``res.error``."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claims": [
                    {"claim": "Pd/C catalyzes Suzuki coupling at RT with mild base"}
                ],
                "composite": None,
                "not_claims": [],
            }
        ),
    )
    strict_result = extract_claim_strict("Pd/C catalyzes Suzuki coupling...")
    plain_result = extract_claim("Pd/C catalyzes Suzuki coupling...")
    assert strict_result == plain_result


def test_extract_claim_strict_still_degrades_to_empty_on_unparseable_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unparseable-but-successful model output is a semantic no-claim, not
    an infra failure — the strict variant does not raise on it."""
    monkeypatch.setattr(
        canon, "route", lambda req: _result(data=None, text="not json at all")
    )
    assert extract_claim_strict("some passage").is_empty


def test_extract_claim_returns_empty_extraction_on_empty_input() -> None:
    assert extract_claim("").is_empty
    assert extract_claim("   ").is_empty


# ── extract_claim_strict_big — P2-10, same contract at BIG tier ────────


def test_extract_claim_strict_big_dispatches_at_big_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Identical parsing/coercion to :func:`extract_claim_strict` — the only
    difference is the ``LlmRequest.tier`` the dispatch is made at."""
    seen_requests: list[Any] = []

    def fake_dispatch(req: Any) -> Any:
        seen_requests.append(req)
        return _result(
            data={
                "claims": [
                    {"claim": "Pd/C catalyzes Suzuki coupling at RT with mild base"}
                ],
                "composite": None,
                "not_claims": [],
            }
        )

    monkeypatch.setattr(canon, "route", fake_dispatch)
    result = extract_claim_strict_big("Pd/C catalyzes Suzuki coupling...")
    assert len(seen_requests) == 1
    assert seen_requests[0].tier == Tier.BIG
    assert result == ClaimExtraction(
        atoms=(
            CanonicalClaim(
                sentence="Pd/C catalyzes Suzuki coupling at RT with mild base",
                scope={},
            ),
        ),
        composite=None,
        not_claims=(),
    )


def test_extract_claim_strict_big_raises_on_dispatch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shares the strict variant's infra-failure posture — a dispatch error
    raises rather than degrading to a silent NO-CLAIM."""
    monkeypatch.setattr(canon, "route", lambda req: _result(error="ECONNREFUSED"))
    with pytest.raises(ExtractionUnavailable, match="ECONNREFUSED"):
        extract_claim_strict_big("some passage")


# ── scope constraints — P1-9 ────────────────────────────────────────────


def test_valid_scope_value_rejects_empty_and_overlong_values() -> None:
    assert not canon._valid_scope_value("material", "")
    assert not canon._valid_scope_value("material", "x" * 1000)
    assert canon._valid_scope_value("material", "graphene")


def test_valid_scope_value_requires_a_digit_in_quantity() -> None:
    """fi176359: ``quantity: "rectangular outline"`` / ``"pin count
    conventions"`` were prose descriptions, not measures — junk scope
    perturbs hub identity (``make_taproot_hub_paper_id``), so quantity
    without a digit is dropped."""
    assert not canon._valid_scope_value("quantity", "rectangular outline")
    assert not canon._valid_scope_value("quantity", "pin count conventions")
    assert canon._valid_scope_value("quantity", "450 h⁻¹")
    assert canon._valid_scope_value("quantity", "92%")


def test_parse_claim_item_drops_junk_quantity_but_keeps_the_claim() -> None:
    """A bad scope value is dropped, never a reason to fail the whole
    claim."""
    item = {
        "claim": "The board specifies pin count conventions.",
        "quantity": "pin count conventions",
        "material": "graphene",
    }
    parsed = canon._parse_claim_item(item)
    assert parsed is not None
    assert parsed.scope == {"material": "graphene"}
    assert "quantity" not in parsed.scope


def test_extract_claim_drops_junk_scope_values_from_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "claims": [
                    {
                        "claim": "The connector follows a rectangular outline.",
                        "quantity": "rectangular outline",
                    }
                ],
                "composite": None,
                "not_claims": [],
            }
        ),
    )
    result = extract_claim("The connector follows a rectangular outline...")
    assert len(result.atoms) == 1
    assert result.atoms[0].scope == {}


def test_extract_claim_returns_empty_extraction_on_unparseable_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        canon, "route", lambda req: _result(data=None, text="not json at all")
    )
    assert extract_claim("some passage").is_empty


# ── ClaimExtraction / _coerce_extraction — parse-time invariants ────────


def test_claim_extraction_is_empty_property() -> None:
    assert ClaimExtraction(atoms=(), composite=None, not_claims=()).is_empty
    atom = CanonicalClaim(sentence="x", scope={})
    assert not ClaimExtraction(atoms=(atom,), composite=None, not_claims=()).is_empty


def test_coerce_extraction_no_atoms_drops_any_composite() -> None:
    """NO-CLAIM invariant: zero atoms always yields composite=None, even if
    the model still emitted one."""
    result = canon._coerce_extraction(
        [], CanonicalClaim(sentence="bundle", scope={}), []
    )
    assert result == ClaimExtraction(atoms=(), composite=None, not_claims=())
    assert result.is_empty
    assert result.composite_source is None


def test_coerce_extraction_lone_atom_no_rejects_folds_composite_away() -> None:
    atom = CanonicalClaim(sentence="x", scope={})
    result = canon._coerce_extraction(
        [atom], CanonicalClaim(sentence="x", scope={}), []
    )
    assert result.composite is None
    assert result.composite_source is None
    assert result.atoms == (atom,)


def test_coerce_extraction_lone_atom_with_reject_keeps_composite() -> None:
    atom = CanonicalClaim(sentence="x", scope={})
    composite = CanonicalClaim(sentence="bundle", scope={})
    nc = NotClaim(text="y", reason="vague")
    result = canon._coerce_extraction([atom], composite, [nc])
    assert result.composite is composite
    assert result.composite_source == "model"
    assert result.not_claims == (nc,)


def test_coerce_extraction_multi_atom_keeps_composite() -> None:
    a1 = CanonicalClaim(sentence="x", scope={})
    a2 = CanonicalClaim(sentence="y", scope={})
    composite = CanonicalClaim(sentence="bundle", scope={})
    result = canon._coerce_extraction([a1, a2], composite, [])
    assert result.composite is composite
    assert result.composite_source == "model"
    assert result.atoms == (a1, a2)


def test_coerce_extraction_multi_atom_without_composite_synthesizes_from_source() -> (
    None
):
    """P1-8: 2+ atoms with no composite no longer discards the whole
    extraction — the composite is synthesized from the source sentence (the
    source *is* the bundle, by construction) instead of degrading to
    NO-CLAIM. fi177585 lost a good 2-atom split to exactly this formatting
    miss."""
    a1 = CanonicalClaim(sentence="x", scope={})
    a2 = CanonicalClaim(sentence="y", scope={})
    result = canon._coerce_extraction(
        [a1, a2], None, [], source_sentence="X does one thing and Y does another."
    )
    assert not result.is_empty
    assert result.atoms == (a1, a2)
    assert result.composite == CanonicalClaim(
        sentence="X does one thing and Y does another.", scope={}
    )
    assert result.composite_source == "coerced"


def test_coerce_extraction_composite_source_marks_model_vs_coerced_vs_none() -> None:
    """``composite_source`` tells a later reader who wrote the composite:
    the model (``"model"``), ``_coerce_extraction`` (``"coerced"``), or
    nobody (``None`` — zero atoms, or a lone atom with nothing rejected)."""
    a1 = CanonicalClaim(sentence="x", scope={})
    a2 = CanonicalClaim(sentence="y", scope={})
    bundle = CanonicalClaim(sentence="bundle", scope={})
    src = "X and Y."
    assert canon._coerce_extraction([a1, a2], None, [], src).composite_source == (
        "coerced"
    )
    assert canon._coerce_extraction([a1, a2], bundle, [], src).composite_source == (
        "model"
    )
    assert canon._coerce_extraction([], None, [], src).composite_source is None
    assert canon._coerce_extraction([], bundle, [], src).composite_source is None
    assert canon._coerce_extraction([a1], None, [], src).composite_source is None
    assert canon._coerce_extraction([a1], bundle, [], src).composite_source is None


def test_coerce_extraction_multi_atom_without_composite_or_source_degrades_to_empty() -> (
    None
):
    """The synthesis fallback still needs *something* to synthesize from —
    with no source sentence available either, this still degrades to
    NO-CLAIM (the bias-safe floor, not the normal path once callers pass
    the source text)."""
    a1 = CanonicalClaim(sentence="x", scope={})
    a2 = CanonicalClaim(sentence="y", scope={})
    result = canon._coerce_extraction([a1, a2], None, [], source_sentence="")
    assert result.is_empty
    assert result == ClaimExtraction(atoms=(), composite=None, not_claims=())


# ── dedup_judge / merge_confirm — bias-safe degrade ─────────────────────


def test_dedup_judge_parses_a_same_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={"verdict": "same", "confidence": 0.92, "rationale": "identical fact"}
        ),
    )
    v = dedup_judge("claim A", "claim B")
    assert v == {
        "verdict": "same",
        "confidence": 0.92,
        "rationale": "identical fact [judge: claude_p:stub-model]",
        "judge": "claude_p:stub-model",
    }


def test_dedup_judge_flags_dispatch_error_not_different(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canon, "route", lambda req: _result(error="boom"))
    v = dedup_judge("claim A", "claim B")
    assert v["verdict"] == "error"
    assert v["confidence"] == 0.0


def test_dedup_judge_degrades_to_different_on_unparseable_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        canon, "route", lambda req: _result(data=None, text="prose, no json")
    )
    v = dedup_judge("claim A", "claim B")
    assert v["verdict"] == "different"
    assert v["confidence"] == 0.0


def test_dedup_judge_rejects_unrecognized_verdict_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed verdict (typo / hallucinated value) never silently
    becomes "same" — it degrades to "different"."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(data={"verdict": "kinda-same", "confidence": 0.99}),
    )
    v = dedup_judge("claim A", "claim B")
    assert v["verdict"] == "different"


def test_dedup_judge_clamps_confidence_to_unit_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(data={"verdict": "same", "confidence": 5.0}),
    )
    v = dedup_judge("a", "b")
    assert v["confidence"] == 1.0


def test_dedup_judge_records_rung(monkeypatch: pytest.MonkeyPatch) -> None:
    """gr639347: a judged verdict names the rung that judged it — ``judge``
    is ``"<rung transport>:<model>"`` off the dispatch result, and the same
    marker is appended to ``rationale`` so a persisted rationale shows it.
    Error verdicts carry neither — nothing judged."""
    monkeypatch.setattr(
        canon,
        "route",
        lambda req: _result(
            data={
                "verdict": "different",
                "confidence": 0.7,
                "rationale": "distinct scopes",
            },
            rung_transport="openai_compat",
            model="anthropic/claude-opus",
        ),
    )
    v = dedup_judge("claim A", "claim B")
    assert v["judge"] == "openai_compat:anthropic/claude-opus"
    assert v["rationale"] == (
        "distinct scopes [judge: openai_compat:anthropic/claude-opus]"
    )

    monkeypatch.setattr(canon, "route", lambda req: _result(error="boom"))
    v = dedup_judge("claim A", "claim B")
    assert v["verdict"] == "error"
    assert "judge" not in v
    assert v["rationale"] == "dispatch error: boom"


def test_merge_confirm_degrades_to_different_on_dispatch_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(canon, "route", lambda req: _result(error="down"))
    v = merge_confirm("a", "b")
    assert v["verdict"] == "different"
    assert v["confidence"] == 0.0


# ── place — deterministic branching ─────────────────────────────────────

_CLAIM = CanonicalClaim(sentence="MOFs have tunable pore geometry", scope={})
_CAND = MergeCandidate(
    hub_ref_id=101, claim="MOFs have tunable pore geometry", distance=0.01
)
_CAND2 = MergeCandidate(hub_ref_id=202, claim="unrelated claim", distance=0.5)


def test_place_attaches_on_high_confidence_same() -> None:
    judged = [(_CAND, _verdict("same", 0.95, "identical"))]
    result = place(_CLAIM, judged)
    assert result == Placement(
        action="attach", hub_ref_id=101, reason="confirmed same (high confidence)"
    )


def test_place_picks_the_first_high_confidence_same_when_several_match() -> None:
    """``judged`` is expected in block()'s distance order — first match wins."""
    judged = [
        (_CAND, _verdict("same", 0.9)),
        (_CAND2, _verdict("same", 0.99)),
    ]
    result = place(_CLAIM, judged)
    assert result.action == "attach"
    assert result.hub_ref_id == 101


def test_place_escalates_low_confidence_same_and_attaches_on_confirm() -> None:
    judged = [(_CAND, _verdict("same", 0.4, "unsure"))]

    def fake_confirm(a: str, b: str) -> Verdict:
        return _verdict("same", 0.9, "confirmed on review")

    result = place(_CLAIM, judged, merge_confirm_fn=fake_confirm)
    assert result == Placement(
        action="attach", hub_ref_id=101, reason="merge-confirmed: confirmed on review"
    )


def test_place_low_confidence_same_not_confirmed_needs_review() -> None:
    """Design #16: a risky merge that BIG doesn't confidently confirm is
    NOT auto-applied — it comes back needs_review, never attach or new."""
    judged = [(_CAND, _verdict("same", 0.4, "unsure"))]

    def fake_confirm(a: str, b: str) -> Verdict:
        return _verdict("different", 0.8, "actually distinct on closer look")

    result = place(_CLAIM, judged, merge_confirm_fn=fake_confirm)
    assert result.action == "needs_review"
    assert result.hub_ref_id == 101  # carries the candidate for the todo


def test_place_low_confidence_same_confirm_also_uncertain_needs_review() -> None:
    """merge_confirm agreeing "same" but still below threshold also
    doesn't auto-apply — still needs_review, not attach."""
    judged = [(_CAND, _verdict("same", 0.4))]

    def fake_confirm(a: str, b: str) -> Verdict:
        return _verdict("same", 0.5, "still not sure")

    result = place(_CLAIM, judged, merge_confirm_fn=fake_confirm)
    assert result.action == "needs_review"


def test_place_new_contradicts_on_confident_contradiction() -> None:
    judged = [(_CAND, _verdict("contradicts", 0.9, "opposite polarity"))]
    result = place(_CLAIM, judged)
    assert result == Placement(
        action="new_contradicts",
        contradicts_hub_ref_id=101,
        reason="opposite polarity",
    )


def test_place_low_confidence_contradiction_mints_unlinked() -> None:
    """A sub-threshold ``contradicts`` must NOT write the edge.

    The edge ``new_contradicts`` would file is a non-blocking ``disputes``
    open question, not the adjudication-only ``contradicts``
    (docs/backlog/disputes-edge-nonblocking-disagreement.md D3) — but an
    unconfirmed single MEDIUM-tier verdict is still not the warrant for
    even a free write. The hub is still minted — the claim is not lost —
    but it lands unlinked, with the suspicion carried in ``reason`` for a
    human (or the systematic filer) to pick up.
    """
    judged = [(_CAND, _verdict("contradicts", 0.84, "maybe opposite"))]
    result = place(_CLAIM, judged)
    assert result.action == "new"
    assert result.contradicts_hub_ref_id is None
    assert "unconfirmed contradiction" in result.reason
    assert "maybe opposite" in result.reason


def test_place_confident_contradiction_wins_over_unconfident_one() -> None:
    """Threshold filtering must not reorder — the first *qualifying*
    candidate is chosen, not the first candidate that happens to say
    "contradicts"."""
    judged = [
        (_CAND, _verdict("contradicts", 0.10, "weak hunch")),
        (_CAND2, _verdict("contradicts", 0.95, "clear opposite")),
    ]
    result = place(_CLAIM, judged)
    assert result.action == "new_contradicts"
    assert result.contradicts_hub_ref_id == 202
    assert result.reason == "clear opposite"


def test_place_same_takes_priority_over_contradicts() -> None:
    judged = [
        (_CAND, _verdict("contradicts", 0.9)),
        (_CAND2, _verdict("same", 0.95)),
    ]
    result = place(_CLAIM, judged)
    assert result.action == "attach"
    assert result.hub_ref_id == 202


def test_place_new_on_all_different() -> None:
    judged = [
        (_CAND, _verdict("different", 0.9)),
        (_CAND2, _verdict("different", 0.7)),
    ]
    result = place(_CLAIM, judged)
    assert result.action == "new"


def test_place_new_on_no_candidates() -> None:
    result = place(_CLAIM, [])
    assert result == Placement(
        action="new", reason="no matching or contradicting candidate"
    )


# ── eval harness — label-collapse mapping ───────────────────────────────


@pytest.mark.parametrize(
    "relation,expected",
    [
        ("equivalent", "same"),
        ("broader", "different"),
        ("narrower", "different"),
        ("orthogonal", "different"),
        ("contradicts", "contradicts"),
    ],
)
def test_collapse_label_maps_fixture_relations(relation: str, expected: str) -> None:
    assert collapse_label(relation) == expected


def test_collapse_label_rejects_unknown_relation() -> None:
    with pytest.raises(ValueError, match="unrecognized fixture relation"):
        collapse_label("subsumes")


def test_eval_canonicalization_scores_a_perfect_judge(tmp_path: Any) -> None:
    fixture = tmp_path / "pairs.jsonl"
    fixture.write_text(
        '{"pair_id": 1, "claim_a": "A", "claim_b": "B", "relation": "equivalent"}\n'
        '{"pair_id": 2, "claim_a": "C", "claim_b": "D", "relation": "orthogonal"}\n'
        '{"pair_id": 3, "claim_a": "E", "claim_b": "F", "relation": "contradicts"}\n',
        encoding="utf-8",
    )
    # A "perfect" stub judge: pair 1 -> same, pair 2 -> different, pair 3 -> contradicts.
    answers: dict[int, canon.Verdict3] = {1: "same", 2: "different", 3: "contradicts"}
    calls: list[tuple[str, str]] = []

    def stub_judge(a: str, b: str) -> Verdict:
        calls.append((a, b))
        idx = len(calls)
        return _verdict(answers[idx], 0.9)

    report = eval_canonicalization(fixture, dedup_judge_fn=stub_judge, progress=False)
    assert isinstance(report, Report)
    assert report.total == 3
    assert report.over_merges == []
    assert report.under_merges == []
    assert calls == [("A", "B"), ("C", "D"), ("E", "F")]


def test_eval_canonicalization_flags_an_over_merge(tmp_path: Any) -> None:
    fixture = tmp_path / "pairs.jsonl"
    fixture.write_text(
        '{"pair_id": 1, "claim_a": "A", "claim_b": "B", "relation": "orthogonal"}\n',
        encoding="utf-8",
    )

    def bad_judge(a: str, b: str) -> Verdict:
        return _verdict("same", 0.9)  # wrong — should be "different"

    report = eval_canonicalization(fixture, dedup_judge_fn=bad_judge, progress=False)
    assert len(report.over_merges) == 1
    assert report.over_merges[0].pair_id == 1
    assert report.over_merge_rate == 1.0


def test_eval_canonicalization_flags_an_under_merge_as_tolerated(tmp_path: Any) -> None:
    fixture = tmp_path / "pairs.jsonl"
    fixture.write_text(
        '{"pair_id": 1, "claim_a": "A", "claim_b": "B", "relation": "equivalent"}\n',
        encoding="utf-8",
    )

    def cautious_judge(a: str, b: str) -> Verdict:
        return _verdict("different", 0.9)  # under-merge — safe direction

    report = eval_canonicalization(
        fixture, dedup_judge_fn=cautious_judge, progress=False
    )
    assert report.over_merges == []
    assert len(report.under_merges) == 1


def test_report_format_renders_confusion_and_rates(tmp_path: Any) -> None:
    fixture = tmp_path / "pairs.jsonl"
    fixture.write_text(
        '{"pair_id": 1, "claim_a": "A", "claim_b": "B", "relation": "orthogonal"}\n',
        encoding="utf-8",
    )
    report = eval_canonicalization(
        fixture, dedup_judge_fn=lambda a, b: _verdict("different", 0.9), progress=False
    )
    text = report.format()
    assert "over-merge" in text
    assert "under-merge" in text
    assert "1 pairs" in text


def test_eval_canonicalization_tallies_an_errored_judge_separately(
    tmp_path: Any,
) -> None:
    """gr462136: a dispatch error is a verdict of ``"error"`` — it is neither
    a merge decision nor silently ``different``. The report counts it apart
    from the confusion matrix and the over/under-merge rates."""
    fixture = tmp_path / "pairs.jsonl"
    fixture.write_text(
        '{"pair_id": 1, "claim_a": "A", "claim_b": "B", "relation": "orthogonal"}\n'
        '{"pair_id": 2, "claim_a": "C", "claim_b": "D", "relation": "equivalent"}\n',
        encoding="utf-8",
    )
    seen: list[str] = []

    def flaky_judge(a: str, b: str) -> Verdict:
        seen.append(a)
        if a == "A":
            return Verdict(
                verdict="error", confidence=0.0, rationale="dispatch error: boom"
            )
        return _verdict("same", 0.9)

    report = eval_canonicalization(fixture, dedup_judge_fn=flaky_judge, progress=False)
    assert report.total == 2
    assert [r.pair_id for r in report.errored] == [1]
    assert report.over_merges == []
    assert report.under_merges == []
    assert sum(report.confusion.values()) == 1
    assert "errored" in report.format()


# ── eval_extraction — the AIDA-Atomic gate (offline, stub extractor) ────

_ATOM_A = CanonicalClaim(sentence="A", scope={})
_ATOM_B = CanonicalClaim(sentence="B", scope={})


def test_eval_extraction_scores_a_perfect_extractor(tmp_path: Any) -> None:
    fixture = tmp_path / "passages.jsonl"
    fixture.write_text(
        '{"id": 1, "passage": "p1", "expected_atom_count": 1, "expected_not_claims": []}\n'
        '{"id": 2, "passage": "p2", "expected_atom_count": 0, "expected_not_claims": []}\n',
        encoding="utf-8",
    )
    answers: dict[int, ClaimExtraction] = {
        1: ClaimExtraction(atoms=(_ATOM_A,), composite=None, not_claims=()),
        2: ClaimExtraction(atoms=(), composite=None, not_claims=()),
    }
    calls: list[str] = []

    def stub_extract(text: str) -> ClaimExtraction:
        calls.append(text)
        return answers[len(calls)]

    report = eval_extraction(fixture, extract_fn=stub_extract, progress=False)
    assert isinstance(report, ExtractionReport)
    assert report.total == 2
    assert report.atom_count_matches == 2
    assert report.atom_count_agreement_rate == 1.0
    assert report.composite_without_atoms_violations == []
    assert report.conjunction_violations == []
    assert calls == ["p1", "p2"]


def test_eval_extraction_flags_a_composite_without_atoms_violation(
    tmp_path: Any,
) -> None:
    fixture = tmp_path / "passages.jsonl"
    fixture.write_text(
        '{"id": 1, "passage": "p1", "expected_atom_count": 0, "expected_not_claims": []}\n',
        encoding="utf-8",
    )
    # A misbehaving stub that bypasses _coerce_extraction's invariant —
    # eval_extraction's hard gate should still catch it.
    bad = ClaimExtraction(
        atoms=(), composite=CanonicalClaim(sentence="bundle", scope={}), not_claims=()
    )
    report = eval_extraction(fixture, extract_fn=lambda t: bad, progress=False)
    assert len(report.composite_without_atoms_violations) == 1
    assert report.composite_without_atoms_violations[0].passage_id == 1


def test_eval_extraction_flags_a_residual_conjunction_atom(tmp_path: Any) -> None:
    fixture = tmp_path / "passages.jsonl"
    fixture.write_text(
        '{"id": 1, "passage": "p1", "expected_atom_count": 1, "expected_not_claims": []}\n',
        encoding="utf-8",
    )
    unsplit = ClaimExtraction(
        atoms=(
            CanonicalClaim(
                sentence="X does A as well as B under the same conditions.",
                scope={},
            ),
        ),
        composite=None,
        not_claims=(),
    )
    report = eval_extraction(fixture, extract_fn=lambda t: unsplit, progress=False)
    assert len(report.conjunction_violations) == 1
    assert report.conjunction_violations[0].conjunction_atoms == [
        unsplit.atoms[0].sentence
    ]


def test_eval_extraction_bare_and_condition_list_is_not_flagged(tmp_path: Any) -> None:
    """Regression guard for the lexical heuristic: a legitimate condition
    list joined by a bare "and" must not be treated as an un-split atom."""
    fixture = tmp_path / "passages.jsonl"
    fixture.write_text(
        '{"id": 1, "passage": "p1", "expected_atom_count": 1, "expected_not_claims": []}\n',
        encoding="utf-8",
    )
    clean = ClaimExtraction(
        atoms=(
            CanonicalClaim(
                sentence="The reaction ran at 300 K and 1 atm, giving 92% yield.",
                scope={},
            ),
        ),
        composite=None,
        not_claims=(),
    )
    report = eval_extraction(fixture, extract_fn=lambda t: clean, progress=False)
    assert report.conjunction_violations == []


def test_eval_extraction_disagreement_is_soft_not_a_violation(tmp_path: Any) -> None:
    """A different atom count than expected is tallied (soft metric) but
    never counted among either hard gate's violations."""
    fixture = tmp_path / "passages.jsonl"
    fixture.write_text(
        '{"id": 1, "passage": "p1", "expected_atom_count": 2, "expected_not_claims": []}\n',
        encoding="utf-8",
    )
    one_atom = ClaimExtraction(atoms=(_ATOM_A,), composite=None, not_claims=())
    report = eval_extraction(fixture, extract_fn=lambda t: one_atom, progress=False)
    assert report.atom_count_matches == 0
    assert report.atom_count_agreement_rate == 0.0
    assert report.composite_without_atoms_violations == []
    assert report.conjunction_violations == []


def test_extraction_report_format_renders_gates_and_metric(tmp_path: Any) -> None:
    fixture = tmp_path / "passages.jsonl"
    fixture.write_text(
        '{"id": 1, "passage": "p1", "expected_atom_count": 1, "expected_not_claims": []}\n',
        encoding="utf-8",
    )
    one_atom = ClaimExtraction(atoms=(_ATOM_A,), composite=None, not_claims=())
    report = eval_extraction(fixture, extract_fn=lambda t: one_atom, progress=False)
    text = report.format()
    assert "atom-count agreement" in text
    assert "composite-without-atoms" in text
    assert "residual conjunction" in text
    assert "1 passages" in text


# ── judge_candidates — concurrent dedup judging ─────────────────────────


def test_judge_candidates_preserves_order_and_runs_concurrently() -> None:
    import threading

    cands = [
        MergeCandidate(hub_ref_id=i, claim=f"claim {i}", distance=0.05 * i)
        for i in range(5)
    ]
    barrier = threading.Barrier(len(cands), timeout=5)

    def judge(a: str, b: str) -> Verdict:
        # Every judgment must be in flight at once or the barrier times out.
        barrier.wait()
        return Verdict(verdict="different", confidence=0.9, rationale=b)

    judged = canon.judge_candidates("query", cands, judge, max_workers=len(cands))

    assert [c.hub_ref_id for c, _ in judged] == [0, 1, 2, 3, 4]
    assert [v["rationale"] for _, v in judged] == [f"claim {i}" for i in range(5)]


def test_judge_candidates_skips_llm_for_far_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    near = MergeCandidate(hub_ref_id=1, claim="near", distance=0.1)
    far = MergeCandidate(hub_ref_id=2, claim="far", distance=0.6)
    seen: list[str] = []

    def judge(a: str, b: str) -> Verdict:
        seen.append(b)
        return Verdict(verdict="same", confidence=0.9, rationale="r")

    judged = canon.judge_candidates("q", [near, far], judge)

    assert seen == ["near"]
    assert judged[1][1]["verdict"] == "different"
    assert judged[1][1]["judge"] == "embedding"
    canon.judge_candidates("q", [far], judge, max_distance=None)
    assert seen == ["near", "far"]
    monkeypatch.setattr(canon.decide, "mode_for", lambda kind: "legacy")
    assert canon.judge_candidate("q", far, judge)["verdict"] == "same"
    assert seen == ["near", "far", "far"]


def test_judge_candidates_carries_caller_contextvars() -> None:
    import contextvars

    var: contextvars.ContextVar[str] = contextvars.ContextVar(
        "judge_ctx", default="unset"
    )
    var.set("caller")
    cands = [MergeCandidate(hub_ref_id=i, claim="c", distance=0.0) for i in range(3)]

    judged = canon.judge_candidates(
        "q",
        cands,
        lambda a, b: Verdict(verdict="different", confidence=1.0, rationale=var.get()),
    )

    assert {v["rationale"] for _, v in judged} == {"caller"}


def test_judge_candidates_propagates_judge_error() -> None:
    cands = [MergeCandidate(hub_ref_id=i, claim="c", distance=0.0) for i in range(3)]

    def judge(a: str, b: str) -> Verdict:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        canon.judge_candidates("q", cands, judge)


def test_judge_candidates_empty() -> None:
    assert canon.judge_candidates("q", [], dedup_judge) == []


# ── dispatch error: retry once, then refuse the mint (gr462136) ─────────


def _err() -> Verdict:
    return Verdict(verdict="error", confidence=0.0, rationale="dispatch error: x")


def test_judge_error_retried_once_then_same_attaches() -> None:
    cands = [MergeCandidate(hub_ref_id=7, claim="c", distance=0.0)]
    calls: list[int] = []

    def judge(a: str, b: str) -> Verdict:
        calls.append(1)
        if len(calls) == 1:
            return _err()
        return Verdict(verdict="same", confidence=0.95, rationale="same")

    judged = canon.judge_candidates("q", cands, judge)
    placement = canon.place(_CLAIM, judged)

    assert len(calls) == 2
    assert placement.action == "attach"
    assert placement.hub_ref_id == 7


def test_judge_error_twice_refuses_mint() -> None:
    from precis.errors import Upstream

    cands = [MergeCandidate(hub_ref_id=i, claim="c", distance=0.0) for i in range(3)]
    calls: list[int] = []

    def judge(a: str, b: str) -> Verdict:
        calls.append(1)
        return _err()

    judged = canon.judge_candidates("q", cands, judge)
    assert len(calls) == 6  # each candidate tried twice
    with pytest.raises(Upstream, match="not minted"):
        canon.place(_CLAIM, judged)


def test_genuine_different_still_mints() -> None:
    cands = [MergeCandidate(hub_ref_id=1, claim="c", distance=0.0)]
    judged = canon.judge_candidates(
        "q",
        cands,
        lambda a, b: Verdict(verdict="different", confidence=0.9, rationale="no"),
    )
    assert canon.place(_CLAIM, judged).action == "new"


def test_dedup_judge_flags_empty_reply_as_error_and_judge_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gr464672: a 200 with blank content is an error, not a "different"."""
    calls: list[int] = []

    def fake_route(req: Any) -> Any:
        calls.append(1)
        return _result(data=None, text="", error=None)

    monkeypatch.setattr(canon, "route", fake_route)
    v = dedup_judge("claim A", "claim B")
    assert v["verdict"] == "error"
    assert v["rationale"] == "empty model reply"

    calls.clear()
    cands = [MergeCandidate(hub_ref_id=7, claim="c", distance=0.0)]
    judged = canon.judge_candidates("q", cands)
    assert len(calls) == 2  # tried, retried once
    assert judged[0][1]["verdict"] == "error"


def test_extract_claim_strict_carries_the_router_failure_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quota-class dispatch failure is an outage with a known horizon,
    never a NO-CLAIM: the exception names the class and the retry instant
    so a backfill reports why and when (docs/backlog/
    llm-quota-failure-classification.md)."""
    from datetime import UTC, datetime

    reset = datetime(2026, 10, 9, 21, 0, tzinfo=UTC)
    res = _result(error="account quota exhausted: You've hit your session limit")
    res.reason_class, res.retry_at = "quota", reset
    monkeypatch.setattr(canon, "route", lambda req: res)
    with pytest.raises(ExtractionUnavailable) as info:
        extract_claim_strict("some passage")
    assert info.value.reason_class == "quota" and info.value.retry_at == reset
    # The lenient extractor still degrades to empty — callers that want the
    # distinction use the strict variant (the backfill does).
    assert extract_claim("some passage").is_empty


# ── proxy-grounded rejection + per-chunk mint cap (gr204874) ────────────


@pytest.mark.parametrize(
    "text",
    [
        "Smith et al. reported that doping tunes the bandgap.",
        "Smith and Jones [4] showed that doping tunes the bandgap.",
        "[12] showed that doping tunes the bandgap.",
        "Doping tunes the bandgap, as reported in [10-15].",
        "Lee et al. showed X. Kim et al. demonstrated Y.",
        "Smith et al. [4] showed that doping tunes the bandgap.",
    ],
)
def test_is_proxy_deferral_flags_attribution(text: str) -> None:
    assert canon.is_proxy_deferral(text)


@pytest.mark.parametrize(
    "text",
    [
        "Pd/C catalyzes Suzuki coupling at room temperature.",
        "Doping showed a clear effect on the bandgap in our samples.",
        "We measured a 0.4 eV gap, as previously reported in [12].",
        "Ribbon A has a 0.4 eV gap, as reported in [12].",
        "Smith et al. reported X. Our DFT run gives a 0.4 eV gap for ribbon A.",
        "",
    ],
)
def test_is_proxy_deferral_passes_self_evidencing_text(text: str) -> None:
    assert not canon.is_proxy_deferral(text)


def test_extract_claim_rejects_proxy_passage_without_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(req):  # pragma: no cover - must not run
        raise AssertionError("route called for a proxy passage")

    monkeypatch.setattr(canon, "route", _boom)
    assert extract_claim("Smith et al. reported that doping tunes the gap.").is_empty


def test_mint_cap_refuses_the_nth_plus_one_and_is_per_chunk() -> None:
    cap = canon.MintCap(limit=2)
    assert cap.admit("pc1", 1)
    assert cap.admit("pc1", 1)
    assert not cap.admit("pc1", 1)  # third from the same chunk
    assert cap.admit("pc2", 2)  # other chunk unaffected
    assert not cap.admit("pc2", 1)
    assert cap.admit("pc1", 0)  # attaches (0 new) are never refused


def test_mint_cap_is_all_or_nothing() -> None:
    cap = canon.MintCap(limit=2)
    assert not cap.admit("pc1", 3)
    assert cap.admit("pc1", 2)  # the refused request reserved nothing


def test_mint_cap_admit_all_reserves_nothing_on_refusal() -> None:
    cap = canon.MintCap(limit=2)
    assert cap.admit("pc1", 2)
    assert not cap.admit_all({"pc2": 1, "pc1": 1})
    assert cap.admit("pc2", 2)  # pc2 was not reserved by the refused call


def test_mint_cap_default_limit_is_module_constant() -> None:
    assert canon.MintCap().limit == canon.MAX_HUBS_PER_CHUNK_PER_RUN == 3


# ── explains — the causal split (migration 0203) ────────────────────────


def _route_payload(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> None:
    monkeypatch.setattr(canon, "route", lambda req: _result(data=payload))


_CAUSAL_CLAIMS = [
    {"claim": "Nanoporous gold oxidizes CO at room temperature."},
    {"claim": "Undercoordinated surface gold atoms of nanoporous gold bind O₂."},
]


def test_extract_claim_parses_explains_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mechanism atom (index 1) explains the effect atom (index 0)."""
    _route_payload(
        monkeypatch,
        {
            "claims": _CAUSAL_CLAIMS,
            "composite": "Nanoporous gold oxidizes CO because its sites bind O₂.",
            "not_claims": [],
            "explains": [[1, 0]],
        },
    )
    result = extract_claim("Nanoporous gold oxidizes CO because its sites bind O₂.")
    assert len(result.atoms) == 2
    assert result.composite is not None
    assert result.explains == ((1, 0),)


def test_extract_claim_missing_or_null_explains_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply that predates the field (key absent) or says null is not an
    error — no pairs."""
    extras: list[dict[str, Any]] = [{}, {"explains": None}, {"explains": []}]
    for extra in extras:
        _route_payload(
            monkeypatch,
            {
                "claims": _CAUSAL_CLAIMS,
                "composite": "bundle",
                "not_claims": [],
                **extra,
            },
        )
        assert extract_claim("passage").explains == ()


@pytest.mark.parametrize(
    "raw",
    [
        "1 explains 0",  # not a list at all
        [[1]],  # wrong arity
        [[1, 0, 1]],  # wrong arity
        [["1", "0"]],  # non-integer
        [[True, 0]],  # bool is not an index
        [[1.0, 0]],  # float
        [{"explains": 1}],  # wrong shape
        [[1, 7]],  # names no claim
        [[1, -1]],  # negative
    ],
)
def test_extract_claim_malformed_explains_becomes_the_bad_sentinel(
    monkeypatch: pytest.MonkeyPatch, raw: Any
) -> None:
    """A malformed pair never crashes the parser and is never silently
    dropped: it is kept as ``BAD_EXPLAINS_PAIR`` for the gate to hold."""
    _route_payload(
        monkeypatch,
        {
            "claims": _CAUSAL_CLAIMS,
            "composite": "bundle",
            "not_claims": [],
            "explains": raw,
        },
    )
    result = extract_claim("passage")
    assert result.explains == (canon.BAD_EXPLAINS_PAIR,)
    assert len(result.atoms) == 2


def test_extract_claim_explains_indices_survive_an_unparseable_claim_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model's indices are positions in ITS claims list. An unparseable
    item (no claim text) shifts every later atom, so the pair is remapped to
    the surviving atoms; a pair that names the dropped item is flagged."""
    _route_payload(
        monkeypatch,
        {
            "claims": [
                {"claim": "Effect atom."},
                {"claim": ""},  # dropped by the parser
                {"claim": "Mechanism atom."},
            ],
            "composite": "bundle",
            "not_claims": [],
            "explains": [[2, 0], [1, 0]],
        },
    )
    result = extract_claim("passage")
    assert [a.sentence for a in result.atoms] == ["Effect atom.", "Mechanism atom."]
    assert result.explains == ((1, 0), canon.BAD_EXPLAINS_PAIR)


def test_extract_claim_duplicate_explains_pairs_collapse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _route_payload(
        monkeypatch,
        {
            "claims": _CAUSAL_CLAIMS,
            "composite": "bundle",
            "not_claims": [],
            "explains": [[1, 0], [1, 0]],
        },
    )
    assert extract_claim("passage").explains == ((1, 0),)


def test_no_claim_extraction_carries_no_explains() -> None:
    result = canon._coerce_extraction([], None, [], explains=((1, 0),))
    assert result.is_empty
    assert result.explains == ()


def test_legacy_single_object_reply_has_no_explains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _route_payload(monkeypatch, {"claim": "A lone legacy-shape claim."})
    assert extract_claim("passage").explains == ()


def test_extract_prompt_carries_the_mechanism_split_rule() -> None:
    """The prompt's P2-13 rule changed from "fold it into the atom it
    explains" to "own atom + explains pair when groundable; inline when too
    vague; never not_claims"."""
    flat = " ".join(canon._EXTRACT_PROMPT.split())
    assert "Fold a mechanism clause" not in flat
    assert "OWN atom" in flat
    assert "[explaining atom index, explained atom index]" in flat
    assert "too vague to stand alone" in flat
    assert 'never put it in "not_claims" and never drop it' in flat
    assert '"explains": [[' in flat
    # a mechanism atom must carry a pair, and the enumeration step lists the
    # mechanism as an assertion (so the coverage check doesn't drift)
    assert (
        "An atom you emit for a mechanism MUST appear in an explains pair; "
        "a mechanism atom with no pair is an error." in flat
    )
    assert "is listed here as its own assertion" in flat
    # the template still formats: only {excerpt} is a placeholder
    assert "PASSAGE:\nsome text" in canon._EXTRACT_PROMPT.format(excerpt="some text")


def test_claim_form_rules_carry_state_variable_conditions() -> None:
    """Rule 3 keeps the state variables a value depends on (potential with
    its reference electrode, electrolyte, illumination, temperature), never
    invents them, and the shared rules reach the extract and qualify prompts."""
    flat = " ".join(canon.CLAIM_FORM_RULES.split())
    assert "reference electrode" in flat
    assert "vs RHE" in flat
    assert "Never invent a condition" in flat
    assert "reference electrode" in " ".join(canon._EXTRACT_PROMPT.split())
    assert "at -0.5 V vs RHE in 0.5 M K₂SO₄" in " ".join(canon._EXTRACT_PROMPT.split())


def test_dedup_judge_sends_condition_and_method_rubric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def check_prompt(request: LlmRequest) -> Any:
        assert request.messages is not None
        prompt = " ".join(request.messages[-1]["content"].split())
        assert "comparable methods" in prompt
        assert "both conclusions apply within the overlap" in prompt
        assert "intervals share an endpoint" in prompt
        assert "from 0.15 to 0.6 GPa are DIFFERENT" in prompt
        return _result(data={"verdict": "different", "confidence": 0.95})

    monkeypatch.setattr(canon, "route", check_prompt)
    assert dedup_judge("claim A", "claim B")["verdict"] == "different"


def test_judge_candidates_judges_unmeasured_placeholder_distance() -> None:
    sibling = MergeCandidate(hub_ref_id=1, claim="sib", distance=1.0, measured=False)
    seen: list[str] = []

    def judge(a: str, b: str) -> Verdict:
        seen.append(b)
        return Verdict(verdict="same", confidence=0.9, rationale="r")

    judged = canon.judge_candidates("q", [sibling], judge)

    assert seen == ["sib"]
    assert judged[0][1]["verdict"] == "same"


def test_merge_candidates_marks_ann_same_passage_hub_unmeasured() -> None:
    ann = [
        MergeCandidate(hub_ref_id=1, claim="a", distance=0.6),
        MergeCandidate(hub_ref_id=2, claim="b", distance=0.6),
    ]
    passage = [
        MergeCandidate(hub_ref_id=2, claim="b", distance=1.0, measured=False),
        MergeCandidate(hub_ref_id=3, claim="c", distance=1.0, measured=False),
    ]

    merged = canon.merge_candidates(ann, passage)

    assert [(c.hub_ref_id, c.measured) for c in merged] == [
        (1, True),
        (2, False),
        (3, False),
    ]
