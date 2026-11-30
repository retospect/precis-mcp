"""Taproot Phase-2 slice 2b — the hub write-path (`src/precis/taproot/hub.py`).

DB-backed (real `refs`/`chunks`/`ref_tags`/`links` via the `store` fixture);
no LLM — `CanonicalClaim`/`Placement` are constructed directly. Pins the
single write door: mint a `TAPROOT:claim` hub, attach typed evidence edges
(guarding role + target), and route every `place()` action.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.errors import BadInput
from precis.handlers.finding import FindingHandler
from precis.identity import make_pub_id, make_taproot_hub_paper_id
from precis.store.types import Tag
from precis.taproot.canon import CanonicalClaim, NotClaim, Placement
from precis.taproot.hub import (
    MERGE_COLLAPSE_RELATION,
    PROPHETIC_EXAMPLE_CAVEAT,
    ExtractionOutcome,
    _is_composite_hub,
    apply_extraction,
    apply_placement,
    attach_evidence,
    link_claims,
    merge_hubs,
    mint_hub,
    refine_claim_sentence,
)
from tests.workers._helpers import seed_chunk, seed_ref

_PUB_ID_RE = re.compile(r"^[a-z2-7]{6}$")

_CLAIM = CanonicalClaim(
    sentence="Pd/C catalyzes Suzuki coupling at room temperature with a mild base.",
    scope={"material": "Pd/C", "method": "Suzuki coupling", "regime": "RT"},
)

#: A sharper wording of ``_CLAIM`` — a distinct claim (distinct pub_id/hub),
#: the kind an editor mints then links back to the original via ``refines``.
_SHARPER_CLAIM = CanonicalClaim(
    sentence=(
        "Pd/C catalyzes aryl-halide Suzuki coupling at 25 °C with K2CO3 in "
        "aqueous ethanol, >90% yield."
    ),
    scope={"material": "Pd/C", "method": "Suzuki coupling", "regime": "RT"},
)

#: A composite claim bundling two conjuncts — the kind that decomposes into
#: atom hubs (docs/backlog/taproot-atomic-claims.md), each linked back to
#: this hub via ``conjunct-of``.
_COMPOSITE_CLAIM = CanonicalClaim(
    sentence=(
        "Carbon nanomaterials have exceptional mechanical characteristics "
        "and enable next-generation electronics."
    ),
    scope={"material": "carbon nanomaterial"},
)

#: One atomic conjunct of ``_COMPOSITE_CLAIM``.
_ATOM_CLAIM = CanonicalClaim(
    sentence="Carbon nanomaterials have exceptional mechanical characteristics.",
    scope={"material": "carbon nanomaterial"},
)

#: A second, distinct conjunct of ``_COMPOSITE_CLAIM``.
_ATOM_CLAIM_2 = CanonicalClaim(
    sentence="Carbon nanomaterials enable next-generation electronics.",
    scope={"material": "carbon nanomaterial"},
)


def _ref_tag(store: Any, ref_id: int, ns: str) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT t.value FROM ref_tags rt JOIN tags t ON t.tag_id = rt.tag_id "
            "WHERE rt.ref_id = %s AND t.namespace = %s",
            (ref_id, ns),
        ).fetchone()
    return row[0] if row else None


def _edge(store: Any, src: int, dst: int) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT relation FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
            (src, dst),
        ).fetchone()
    return row[0] if row else None


def _link_meta(store: Any, src: int, dst: int) -> dict[str, Any]:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT meta FROM links WHERE src_ref_id = %s AND dst_ref_id = %s",
            (src, dst),
        ).fetchone()
    assert row is not None
    return dict(row[0] or {})


def _pub_id(store: Any, ref_id: int) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT id_value FROM ref_identifiers "
            "WHERE ref_id = %s AND id_kind = 'pub_id'",
            (ref_id,),
        ).fetchone()
    return row[0] if row else None


def _finding_body(store: Any, ref_id: int) -> str | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT text FROM chunks WHERE ref_id = %s AND ord = 0 "
            "AND chunk_kind = 'finding_body'",
            (ref_id,),
        ).fetchone()
    return row[0] if row else None


# ── mint_hub ────────────────────────────────────────────────────────────


def test_mint_hub_creates_a_taproot_claim_finding(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)

    with store.pool.connection() as conn:
        kind = conn.execute(
            "SELECT kind FROM refs WHERE ref_id = %s", (hub,)
        ).fetchone()[0]
    assert kind == "finding"
    assert _ref_tag(store, hub, "TAPROOT") == "claim"
    assert _ref_tag(store, hub, "STATUS") == "canonical"
    assert _finding_body(store, hub) == _CLAIM.sentence


def test_mint_hub_surfaces_under_default_status_finding_search(store: Any) -> None:
    """A hub carries ``STATUS:canonical``, off the chase-status axis, so a
    ``tags=['TAPROOT:claim']`` search must find it *without* an explicit
    ``status=`` — the ``established`` chase default would otherwise hide
    every hub (the wart this fix closes)."""
    hub = mint_hub(store, _CLAIM)
    handler = FindingHandler(hub=Hub(store=store))

    out = handler.search(tags=["TAPROOT:claim"])
    assert str(hub) in out.body

    # An explicit status= still wins verbatim: the hub is `canonical`, not
    # `established`, so asking for `established` finds nothing.
    established_only = handler.search(tags=["TAPROOT:claim"], status="established")
    assert str(hub) not in established_only.body


def test_mint_hub_mints_a_citable_pub_id(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)

    pub_id = _pub_id(store, hub)
    assert pub_id is not None
    assert _PUB_ID_RE.match(pub_id)


def test_mint_hub_pub_id_is_deterministic_over_claim_content(store: Any) -> None:
    # The pub_id a freshly-minted hub gets matches the pure seed derivation
    # (make_taproot_hub_paper_id -> make_pub_id) for that same claim content
    # -- i.e. the seed is a function of claim.sentence/claim.scope alone,
    # not of ref_id or insertion order. (We don't mint a *second* hub for
    # the identical claim here: canonicalization is supposed to prevent
    # two hubs for one claim, and doing so would legitimately collide on
    # the ref_identifiers (id_kind, id_value) UNIQUE constraint -- that's
    # a real-dup guard, not something this determinism check exercises.)
    hub = mint_hub(store, _CLAIM)

    expected = make_pub_id(make_taproot_hub_paper_id(_CLAIM.sentence, _CLAIM.scope))
    assert _pub_id(store, hub) == expected

    # Same claim content via an equal-but-distinct CanonicalClaim instance
    # (fresh dict) reproduces the identical seed/pub_id.
    same_claim = CanonicalClaim(sentence=_CLAIM.sentence, scope=dict(_CLAIM.scope))
    again = make_pub_id(
        make_taproot_hub_paper_id(same_claim.sentence, same_claim.scope)
    )
    assert again == expected


def test_mint_hub_round_trip_mismatch_raises_and_writes_nothing(
    store: Any, monkeypatch: Any
) -> None:
    """A ``store.insert_ref`` that silently truncates the title (the
    historical stale-MCP failure mode,
    docs/backlog/hub-title-200-truncation-via-stale-mcp.md) must raise
    ``TitleRoundTripError`` and leave no trace of the hub -- the mint's
    savepoint (and, at the top level, its ``store.tx()``) rolls back."""
    from precis.taproot.hub import TitleRoundTripError

    orig_insert_ref = store.insert_ref

    def _truncating_insert_ref(*, title: str | None = None, **kw: Any) -> Any:
        return orig_insert_ref(title=(title[:5] if title else title), **kw)

    monkeypatch.setattr(store, "insert_ref", _truncating_insert_ref)

    with pytest.raises(TitleRoundTripError, match="round-trip mismatch"):
        mint_hub(store, _CLAIM)

    expected_pub_id = make_pub_id(
        make_taproot_hub_paper_id(_CLAIM.sentence, _CLAIM.scope)
    )
    assert _pub_id_ref(store, expected_pub_id) is None


def test_mint_hub_pub_id_resolves_back_to_the_hub(store: Any) -> None:
    # Mirrors resolve.py::_lookup_finding's query shape: pub_id -> ref_id.
    hub = mint_hub(store, _CLAIM)
    pub_id = _pub_id(store, hub)

    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT r.ref_id FROM ref_identifiers ri "
            "JOIN refs r ON r.ref_id = ri.ref_id "
            "WHERE ri.id_kind = 'pub_id' AND ri.id_value = %s "
            "AND r.retired_at IS NULL",
            (pub_id,),
        ).fetchone()

    assert row is not None
    assert row[0] == hub


def _pub_id_ref(store: Any, pub_id: str) -> int | None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT ref_id FROM ref_identifiers WHERE id_kind = 'pub_id' AND id_value = %s",
            (pub_id,),
        ).fetchone()
    return int(row[0]) if row else None


def _pub_id_count(store: Any, ref_id: int) -> int:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM ref_identifiers "
            "WHERE ref_id = %s AND id_kind = 'pub_id'",
            (ref_id,),
        ).fetchone()
    return int(row[0]) if row else 0


def _card_ords(store: Any, ref_id: int) -> list[int]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT ord FROM chunks WHERE ref_id = %s AND ord < 0", (ref_id,)
        ).fetchall()
    return sorted(int(r[0]) for r in rows)


def _ref_title(store: Any, ref_id: int) -> str:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT title FROM refs WHERE ref_id = %s", (ref_id,)
        ).fetchone()
    return str(row[0]) if row else ""


# ── refine_claim_sentence ────────────────────────────────────────────────


def test_refine_claim_sentence_updates_title_and_body(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    new_sentence = "Pd/C reliably catalyzes Suzuki coupling of aryl halides at RT."

    result = refine_claim_sentence(store, hub, new_sentence)

    assert result["hub_ref_id"] == hub
    assert result["old_title"] == _CLAIM.sentence
    assert result["new_title"] == new_sentence
    assert _ref_title(store, hub) == new_sentence
    assert _finding_body(store, hub) == new_sentence


def test_refine_claim_sentence_replaces_ord0_chunk_not_updates_in_place(
    store: Any,
) -> None:
    """The old ord=0 finding_body row is gone (a fresh chunk_id lands at
    the same ord=0 slot) -- DELETE+INSERT, never an in-place UPDATE."""
    hub = mint_hub(store, _CLAIM)
    with store.pool.connection() as conn:
        old_chunk_id = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0", (hub,)
        ).fetchone()[0]

    refine_claim_sentence(store, hub, "A reworded, sharper claim sentence.")

    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id, text FROM chunks WHERE ref_id = %s AND ord = 0", (hub,)
        ).fetchone()
    assert row is not None
    new_chunk_id, text = row
    assert new_chunk_id != old_chunk_id
    assert text == "A reworded, sharper claim sentence."
    # The old chunk_id is truly gone (not just superseded) -- DELETE, not append.
    with store.pool.connection() as conn:
        stale = conn.execute(
            "SELECT 1 FROM chunks WHERE chunk_id = %s", (old_chunk_id,)
        ).fetchone()
    assert stale is None


def test_refine_claim_sentence_drops_stale_card_variants(store: Any) -> None:
    """No pass derives a hub's card_combined at all (see the docstring) --
    the retitle door deletes ord<0 rows so a stale card can never keep
    matching the OLD wording anywhere. canon.block indexes the ord=0
    finding_body instead, which step 2 re-emits."""
    hub = mint_hub(store, _CLAIM)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO chunks (ref_id, ord, chunk_kind, text) "
            "VALUES (%s, -1, 'card_combined', %s)",
            (hub, _CLAIM.sentence),
        )
        conn.commit()
    assert _card_ords(store, hub) == [-1]

    refine_claim_sentence(store, hub, "A different, reworded claim sentence.")

    assert _card_ords(store, hub) == []


def test_block_finds_a_minted_hub_that_has_no_card_combined(store: Any) -> None:
    """The 2026-08-19 dedup outage, as a regression.

    ``block`` used to ANN-retrieve over ``card_combined`` (``ord=-1``), a
    chunk *no* code path writes for a claim hub — so a hub minted through
    the ordinary door was invisible to dedup and a second mint of the same
    claim forked a duplicate. In prod that left 187 of 1,524 hubs indexed.
    Here: mint a hub, embed only what ``mint_hub`` actually writes, and
    require ``block`` to return it.
    """
    from precis.taproot.canon import block
    from tests.workers._helpers import make_mock_bge_m3

    hub = mint_hub(store, _CLAIM)
    embedder = make_mock_bge_m3()

    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0 "
            "AND chunk_kind = 'finding_body' AND retired_at IS NULL",
            (hub,),
        ).fetchone()
        assert row is not None, "mint_hub must write an ord=0 finding_body chunk"
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status) "
            "VALUES (%s, %s, %s, 'ok')",
            (row[0], "bge-m3", embedder.embed_one(_CLAIM.sentence)),
        )
        conn.commit()
        # No ord<0 card exists, and nothing in the codebase would write one.
        cards = conn.execute(
            "SELECT count(*) FROM chunks WHERE ref_id = %s AND ord < 0", (hub,)
        ).fetchone()
    assert cards is not None and cards[0] == 0

    candidates = block(_CLAIM, store, embedder)

    assert [c.hub_ref_id for c in candidates] == [hub]


def test_block_excludes_taproot_claim_without_status_canonical(store: Any) -> None:
    """docs/backlog/claim-hub-definition-divergence.md — a finding carrying
    ``TAPROOT:claim`` but ``STATUS:established`` (a chase-tree finding
    mid-lifecycle, never minted through ``mint_hub``) must never be offered
    as a dedup merge candidate, even when its ``finding_body`` embedding is
    the *exact* nearest neighbour to the query claim. This is the
    over-merge direction the Phase-1 gate exists to keep at zero.
    """
    from precis.taproot.canon import block
    from tests.workers._helpers import make_mock_bge_m3

    embedder = make_mock_bge_m3()

    # A real hub, for a different claim, so it is never the nearest match.
    other_claim = CanonicalClaim(
        sentence="Graphene exhibits a tensile strength of ~130 GPa.",
        scope={},
    )
    hub = mint_hub(store, other_claim)
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0 "
            "AND chunk_kind = 'finding_body' AND retired_at IS NULL",
            (hub,),
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status) "
            "VALUES (%s, %s, %s, 'ok')",
            (row[0], "bge-m3", embedder.embed_one(other_claim.sentence)),
        )
        conn.commit()

    # A chase-tree finding, never minted: TAPROOT:claim without
    # STATUS:canonical. Its finding_body is verbatim the query claim's own
    # sentence, so its embedding is the exact (zero-distance) nearest
    # neighbour -- the strongest case for the over-merge bug.
    chase_ref = seed_ref(store, title=_CLAIM.sentence, kind="finding")
    seed_chunk(
        store, ref_id=chase_ref, text=_CLAIM.sentence, ord=0, chunk_kind="finding_body"
    )
    store.add_tag(chase_ref, Tag.closed("TAPROOT", "claim"), set_by="system")
    store.add_tag(chase_ref, Tag.closed("STATUS", "established"), set_by="system")
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT chunk_id FROM chunks WHERE ref_id = %s AND ord = 0 "
            "AND chunk_kind = 'finding_body' AND retired_at IS NULL",
            (chase_ref,),
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO chunk_embeddings (chunk_id, embedder, vector, status) "
            "VALUES (%s, %s, %s, 'ok')",
            (row[0], "bge-m3", embedder.embed_one(_CLAIM.sentence)),
        )
        conn.commit()

    candidates = block(_CLAIM, store, embedder)

    assert chase_ref not in [c.hub_ref_id for c in candidates]


def test_refine_claim_sentence_mints_new_pub_id_and_keeps_old_as_alias(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    old_pub_id = _pub_id(store, hub)
    assert old_pub_id is not None
    new_sentence = "An entirely different wording of the catalysis claim."

    result = refine_claim_sentence(store, hub, new_sentence)

    expected_new_pub_id = make_pub_id(
        make_taproot_hub_paper_id(new_sentence, _CLAIM.scope)
    )
    assert result["pub_id"] == expected_new_pub_id
    assert result["pub_id"] != old_pub_id
    assert result["pub_id_alias_kept"] is True

    # Both pub_ids still resolve to the same hub -- the old handle keeps
    # working for prose that already cited it.
    assert _pub_id_ref(store, old_pub_id) == hub
    assert _pub_id_ref(store, expected_new_pub_id) == hub
    assert _pub_id_count(store, hub) == 2


def test_refine_claim_sentence_identical_resulting_sentence_is_a_noop_on_identifiers(
    store: Any,
) -> None:
    """Rewording to text that hashes to the SAME pub_id (e.g. only
    whitespace/case differences normalize_text_for_hash absorbs, or a
    revert to the original wording) writes no new ref_identifiers row."""
    hub = mint_hub(store, _CLAIM)
    assert _pub_id_count(store, hub) == 1

    result = refine_claim_sentence(store, hub, _CLAIM.sentence)

    assert result["pub_id"] == _pub_id(store, hub)
    assert result["pub_id_alias_kept"] is False
    assert _pub_id_count(store, hub) == 1


def test_refine_claim_sentence_rejects_pub_id_collision_with_another_ref(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    other_sentence = "Some other, already-canonicalized claim sentence."
    other_hub = mint_hub(store, CanonicalClaim(sentence=other_sentence, scope={}))

    with pytest.raises(ValueError, match=f"ref_id={other_hub}"):
        refine_claim_sentence(store, hub, other_sentence, scope={})

    # Nothing was written on the collision -- rolled back atomically.
    assert _ref_title(store, hub) == _CLAIM.sentence[:200]
    assert _finding_body(store, hub) == _CLAIM.sentence


def test_refine_claim_sentence_round_trip_mismatch_raises_and_rolls_back(
    store: Any, monkeypatch: Any
) -> None:
    """A ``store.update_ref`` that silently truncates the title must raise
    ``TitleRoundTripError`` and leave the hub's title/body untouched -- the
    whole reword rolls back rather than persisting a truncated title."""
    from precis.taproot.hub import TitleRoundTripError

    hub = mint_hub(store, _CLAIM)
    orig_update_ref = store.update_ref

    def _truncating_update_ref(
        ref_id: int, *, title: str | None = None, **kw: Any
    ) -> Any:
        return orig_update_ref(ref_id, title=(title[:5] if title else title), **kw)

    monkeypatch.setattr(store, "update_ref", _truncating_update_ref)

    with pytest.raises(TitleRoundTripError, match="round-trip mismatch"):
        refine_claim_sentence(store, hub, "A reworded, sharper claim sentence.")

    # Nothing was written -- rolled back atomically (title AND body chunk).
    assert _ref_title(store, hub) == _CLAIM.sentence
    assert _finding_body(store, hub) == _CLAIM.sentence


def test_refine_claim_sentence_rejects_non_hub(store: Any) -> None:
    plain = seed_ref(store, title="a plain finding", kind="finding")
    with pytest.raises(ValueError, match="not a TAPROOT:claim hub"):
        refine_claim_sentence(store, plain, "a new sentence")


@pytest.mark.parametrize(
    ("state", "refused"),
    [
        ("candidate", False),
        ("reviewed", False),
        ("signed", True),
        ("anchored", True),
        ("published", True),
    ],
)
def test_refine_claim_sentence_refuses_an_irreversible_hub(
    store: Any, state: str, refused: bool
) -> None:
    """An anchored/published nanopub froze the hub's identity: a reword or
    rescope must not silently diverge the live hub from it (supersede
    instead). Only candidate/reviewed rows without signed artifacts stay editable."""
    from precis.taproot.hub import HubFrozenError

    hub = mint_hub(store, _CLAIM)
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO nanopub_publish (claim_ref_id, state) VALUES (%s, %s)",
            (hub, state),
        )
        conn.commit()
    if refused:
        with pytest.raises(HubFrozenError, match=f"{state} nanopub"):
            refine_claim_sentence(store, hub, "A reworded, sharper claim sentence.")
        assert store.fetch_refs_by_ids([hub])[hub].title == _CLAIM.sentence
    else:
        refine_claim_sentence(store, hub, "A reworded, sharper claim sentence.")


def test_refine_claim_sentence_rejects_empty_sentence(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    with pytest.raises(ValueError, match="non-empty sentence"):
        refine_claim_sentence(store, hub, "   ")


def test_refine_claim_sentence_scope_override_replaces_meta_scope(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    new_scope = {"material": "Pd/C", "method": "Suzuki coupling", "regime": "80C"}

    result = refine_claim_sentence(store, hub, _CLAIM.sentence, scope=new_scope)

    ref = store.get_ref(kind="finding", id=hub)
    assert (ref.meta or {}).get("scope") == new_scope
    # Same sentence, different scope -> different pub_id (scope feeds the hash).
    expected = make_pub_id(make_taproot_hub_paper_id(_CLAIM.sentence, new_scope))
    assert result["pub_id"] == expected
    assert _pub_id_ref(store, expected) == hub


# ── attach_evidence ─────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["establishes", "corroborates", "contradicts"])
def test_attach_evidence_writes_paper_to_hub_edge(store: Any, role: str) -> None:
    hub = mint_hub(store, _CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=paper,
        role=role,
        meta={"support": "yes", "char_offset": 142},
    )

    # Directed paper -> hub.
    assert _edge(store, paper, hub) == role
    assert _edge(store, hub, paper) is None


def test_attach_evidence_reads_back_inbound_on_the_hub(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")
    attach_evidence(store, hub_ref_id=hub, paper_ref_id=paper, role="establishes")

    inbound = store.links_for(hub, direction="in", relation="establishes")
    assert any(link.src_ref_id == paper for link in inbound)


def test_attach_evidence_rejects_unknown_role(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")
    with pytest.raises(BadInput):
        attach_evidence(store, hub_ref_id=hub, paper_ref_id=paper, role="supports")


def test_attach_evidence_rejects_non_claim_target(store: Any) -> None:
    paper = seed_ref(store, title="Collins 2006", kind="paper")

    # A finding NOT tagged TAPROOT:claim (an editorial review note).
    review = seed_ref(store, title="acronym unexpanded", kind="finding")
    with store.pool.connection() as conn:
        store.add_tag(
            review, Tag.closed("TAPROOT", "review"), set_by="agent", conn=conn
        )
        conn.commit()
    with pytest.raises(BadInput):
        attach_evidence(
            store, hub_ref_id=review, paper_ref_id=paper, role="establishes"
        )

    # A non-finding ref is never a hub.
    with pytest.raises(BadInput):
        attach_evidence(store, hub_ref_id=paper, paper_ref_id=paper, role="establishes")


# ── attach_evidence — deterministic prophetic-example caveat ───────────
# (patent-evidence-parity phase 4: PATENT_EXAMPLE:prophetic on the
# grounding chunk -> a fixed caveat appended in attach_evidence itself,
# mechanically, never via the verify LLM.)


def _tag_chunk(store: Any, ref_id: int, ord_: int, ns: str, value: str) -> None:
    with store.pool.connection() as conn:
        store.add_tag(
            ref_id, Tag.closed(ns, value), set_by="system", pos=ord_, conn=conn
        )
        conn.commit()


def test_attach_evidence_appends_prophetic_caveat_for_patent_source(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    patent = seed_ref(store, title="EP1 prophetic probe", kind="patent")
    seed_chunk(store, ref_id=patent, text="the mixture is stirred", ord=0)
    _tag_chunk(store, patent, 0, "PATENT_EXAMPLE", "prophetic")

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=patent,
        role="corroborates",
        meta={"support": "yes", "caveats": [], "source_handle": f"ref{patent}~0"},
    )

    meta = _link_meta(store, patent, hub)
    assert meta["caveats"] == [PROPHETIC_EXAMPLE_CAVEAT]


def test_attach_evidence_no_caveat_for_worked_patent_chunk(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    patent = seed_ref(store, title="EP1 worked probe", kind="patent")
    seed_chunk(store, ref_id=patent, text="the mixture was stirred", ord=0)
    _tag_chunk(store, patent, 0, "PATENT_EXAMPLE", "worked")

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=patent,
        role="corroborates",
        meta={"support": "yes", "caveats": [], "source_handle": f"ref{patent}~0"},
    )

    assert _link_meta(store, patent, hub)["caveats"] == []


def test_attach_evidence_no_caveat_for_untagged_patent_chunk(store: Any) -> None:
    """The classifier is async — an as-yet-unclassified chunk gets NO
    caveat, same as ``worked``/``none``: silence is the default."""
    hub = mint_hub(store, _CLAIM)
    patent = seed_ref(store, title="EP1 untagged probe", kind="patent")
    seed_chunk(store, ref_id=patent, text="an unclassified description passage", ord=0)

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=patent,
        role="corroborates",
        meta={"support": "yes", "caveats": [], "source_handle": f"ref{patent}~0"},
    )

    assert _link_meta(store, patent, hub)["caveats"] == []


def test_attach_evidence_no_caveat_for_paper_source(store: Any) -> None:
    """A paper-source edge is untouched -- the caveat lookup is patent-only
    (a ``PATENT_EXAMPLE`` tag never even exists on a paper chunk)."""
    hub = mint_hub(store, _CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")
    seed_chunk(store, ref_id=paper, text="a paper body paragraph", ord=0)

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=paper,
        role="corroborates",
        meta={"support": "yes", "caveats": [], "source_handle": f"ref{paper}~0"},
    )

    assert _link_meta(store, paper, hub)["caveats"] == []


def test_attach_evidence_prophetic_caveat_not_duplicated(store: Any) -> None:
    """Re-verify (or a verdict that already independently named the same
    caveat) never doubles it up."""
    hub = mint_hub(store, _CLAIM)
    patent = seed_ref(store, title="EP1 dedup probe", kind="patent")
    seed_chunk(store, ref_id=patent, text="the catalyst may be prepared by", ord=0)
    _tag_chunk(store, patent, 0, "PATENT_EXAMPLE", "prophetic")

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=patent,
        role="corroborates",
        meta={
            "support": "yes",
            "caveats": [PROPHETIC_EXAMPLE_CAVEAT],
            "source_handle": f"ref{patent}~0",
        },
    )

    assert _link_meta(store, patent, hub)["caveats"] == [PROPHETIC_EXAMPLE_CAVEAT]


# ── attach_evidence — computed pathway sources ──────────────────────────
# (slice 1:
# a pathway attaches as weaker-tier evidence once its own trust
# summary says the barrier is available.)


def _seed_pathway_kind(store: Any) -> None:
    """Idempotently seed the ``pathway`` ref kind (+ its ``pathway_body``
    chunk kind) directly, mirroring
    ``src/precis_pathway/migrations/0001_pathway_kind.sql`` verbatim.

    The plain ``store`` fixture only carries the precis-core migration
    ledger — ``pathway`` is a plugin kind (``precis_pathway``'s own
    migration namespace), same as ``tests/test_pathway_plugin.py``'s
    ``pathway_store`` fixture applies. Inlined here (rather than importing
    ``precis_pathway`` and globbing its migrations dir) so this hub.py-only
    test file doesn't take on the plugin's heavier import surface just to
    seed one vocabulary row.
    """
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO kinds (slug, is_numeric, title, description) "
            "VALUES ('pathway', FALSE, 'Reaction pathway (autocatpath)', "
            "'A catalyst reaction-network exploration (autocatpath).') "
            "ON CONFLICT (slug) DO NOTHING"
        )
        conn.execute(
            "INSERT INTO chunk_kinds (slug, is_card, description) "
            "VALUES ('pathway_body', FALSE, "
            "'autocatpath pathway methods paragraph.') "
            "ON CONFLICT (slug) DO NOTHING"
        )
        conn.commit()


def _seed_pathway(
    store: Any,
    *,
    slug: str = "probe-rx-abc123",
    content_key: str | None = "sha-abc123",
    barrier_available: bool = True,
    status: str = "ready",
    links: list[dict[str, Any]] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> int:
    """Insert a minimal ``pathway`` ref carrying a catpath-shaped ``meta``
    (:func:`precis_pathway.persist.pathway_meta`'s output shape:
    ``content_key``/``status`` top-level, ``trust_summary`` nested under
    ``results``, ``links`` under ``graph`` — the rows the magnitude
    re-check reads ``barrier``/``barrier_std`` off)."""
    _seed_pathway_kind(store)
    meta: dict[str, Any] = {
        "status": status,
        "results": {"trust_summary": {"barrier": {"available": barrier_available}}},
    }
    if links is not None:
        meta["graph"] = {"links": links}
    if content_key is not None:
        meta["content_key"] = content_key
    if extra_meta:
        meta.update(extra_meta)
    ref = store.insert_ref(
        kind="pathway", slug=slug, title=f"pathway {slug}", meta=meta
    )
    return int(ref.id)


def test_attach_evidence_pathway_with_barrier_available_corroborates(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(store, slug="probe-rx-aaa111", content_key="sha-aaa111")

    attach_evidence(store, hub_ref_id=hub, paper_ref_id=pathway, role="corroborates")

    assert _edge(store, pathway, hub) == "corroborates"
    edge_meta = _link_meta(store, pathway, hub)
    assert edge_meta["tier"] == "computed"
    assert edge_meta["content_key"] == "sha-aaa111"
    assert edge_meta["pathway_ref_id"] == pathway


def test_attach_evidence_pathway_barrier_unavailable_refuses(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(
        store,
        slug="probe-rx-bbb222",
        content_key="sha-bbb222",
        barrier_available=False,
    )

    with pytest.raises(BadInput, match="barrier.available"):
        attach_evidence(
            store, hub_ref_id=hub, paper_ref_id=pathway, role="corroborates"
        )


def test_attach_evidence_pathway_superseded_refuses_naming_superseded_by(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(
        store,
        slug="probe-rx-ccc333",
        content_key="sha-ccc333",
        status="superseded",
        extra_meta={"superseded_by": 999999},
    )

    with pytest.raises(BadInput, match="999999"):
        attach_evidence(
            store, hub_ref_id=hub, paper_ref_id=pathway, role="corroborates"
        )


def test_attach_evidence_pathway_without_content_key_refuses(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(store, slug="probe-rx-ddd444", content_key=None)

    with pytest.raises(BadInput, match="content_key"):
        attach_evidence(
            store, hub_ref_id=hub, paper_ref_id=pathway, role="corroborates"
        )


# ── magnitude re-check — the compute analogue of _validate_quote ────────
# (same item, "Magnitude re-check": a claim's stated barrier is re-read
# against the pathway's own graph.links barriers, at attach AND at read.)


def test_attach_evidence_pathway_matching_claimed_barrier_attaches(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(
        store,
        slug="probe-rx-eee555",
        content_key="sha-eee555",
        links=[
            {"source": "A", "target": "B", "barrier": 1.21, "barrier_std": 0.08},
            # supply bridges carry no activation barrier and never match
            {"source": "S", "target": "A", "kind": "supply", "delta_e": 0.3},
        ],
    )

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=pathway,
        role="corroborates",
        meta={"claimed_barrier": 1.2},
    )

    edge_meta = _link_meta(store, pathway, hub)
    assert edge_meta["claimed_barrier"] == 1.2
    assert edge_meta["tier"] == "computed"


def test_attach_evidence_pathway_mismatched_claimed_barrier_refuses(
    store: Any,
) -> None:
    """Stated 2.0 eV vs computed 1.2±0.08 eV — beyond 2*barrier_std (the
    claim gave no uncertainty), refused naming both numbers."""
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(
        store,
        slug="probe-rx-fff666",
        content_key="sha-fff666",
        links=[{"source": "A", "target": "B", "barrier": 1.2, "barrier_std": 0.08}],
    )

    with pytest.raises(BadInput, match="2.*1.2"):
        attach_evidence(
            store,
            hub_ref_id=hub,
            paper_ref_id=pathway,
            role="corroborates",
            meta={"claimed_barrier": 2.0},
        )
    assert _edge(store, pathway, hub) is None


def test_attach_evidence_pathway_claimed_barrier_within_two_std_attaches(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(
        store,
        slug="probe-rx-ggg777",
        content_key="sha-ggg777",
        links=[{"source": "A", "target": "B", "barrier": 1.2, "barrier_std": 0.1}],
    )

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=pathway,
        role="corroborates",
        meta={"claimed_barrier": 1.39},  # |Δ| = 0.19 < 2 * 0.1
    )
    assert _edge(store, pathway, hub) == "corroborates"


def test_attach_evidence_pathway_claimed_barrier_stated_uncertainty(
    store: Any,
) -> None:
    """A stated uncertainty REPLACES the 2*barrier_std tolerance: 0.15 eV
    of claimed slack admits |Δ| = 0.12 even though that exceeds 2*0.03."""
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(
        store,
        slug="probe-rx-hhh888",
        content_key="sha-hhh888",
        links=[{"source": "A", "target": "B", "barrier": 1.2, "barrier_std": 0.03}],
    )

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=pathway,
        role="corroborates",
        meta={"claimed_barrier": 1.32, "claimed_barrier_std": 0.15},
    )
    assert _edge(store, pathway, hub) == "corroborates"


def test_attach_evidence_pathway_claimed_barrier_any_step_matches(
    store: Any,
) -> None:
    """The stated value need only match SOME reaction step — a sub-step
    barrier is still the pathway's own number."""
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(
        store,
        slug="probe-rx-iii999",
        content_key="sha-iii999",
        links=[
            {"source": "A", "target": "B", "barrier": 0.8, "barrier_std": 0.05},
            {"source": "B", "target": "C", "barrier": 1.2, "barrier_std": 0.05},
        ],
    )

    attach_evidence(
        store,
        hub_ref_id=hub,
        paper_ref_id=pathway,
        role="corroborates",
        meta={"claimed_barrier": 0.82},
    )
    assert _edge(store, pathway, hub) == "corroborates"


def test_attach_evidence_pathway_claimed_barrier_no_graph_refuses(
    store: Any,
) -> None:
    """A claim that states a number the pathway never produced has
    nothing to stand on."""
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(store, slug="probe-rx-jjj000", content_key="sha-jjj")

    with pytest.raises(BadInput, match="no reaction-step barrier"):
        attach_evidence(
            store,
            hub_ref_id=hub,
            paper_ref_id=pathway,
            role="corroborates",
            meta={"claimed_barrier": 1.0},
        )


def test_attach_evidence_pathway_non_numeric_claimed_barrier_refuses(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(store, slug="probe-rx-kkk111", content_key="sha-kkk")

    with pytest.raises(BadInput, match="claimed_barrier"):
        attach_evidence(
            store,
            hub_ref_id=hub,
            paper_ref_id=pathway,
            role="corroborates",
            meta={"claimed_barrier": "high"},
        )


def test_attach_evidence_pathway_without_claimed_barrier_unchecked(
    store: Any,
) -> None:
    """No stated barrier → no magnitude check (the web door attaches
    without one)."""
    hub = mint_hub(store, _CLAIM)
    pathway = _seed_pathway(store, slug="probe-rx-lll222", content_key="sha-lll")

    attach_evidence(store, hub_ref_id=hub, paper_ref_id=pathway, role="corroborates")
    assert _edge(store, pathway, hub) == "corroborates"


# ── apply_placement — routes every place() action ───────────────────────


def test_apply_placement_attach(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    paper = seed_ref(store, title="Corroborator 2010", kind="paper")

    out = apply_placement(
        store,
        _CLAIM,
        Placement(action="attach", hub_ref_id=hub),
        paper_ref_id=paper,
    )

    assert out == hub
    assert _edge(store, paper, hub) == "corroborates"  # default role


def test_apply_placement_new_mints_and_attaches(store: Any) -> None:
    paper = seed_ref(store, title="Originator 2001", kind="paper")

    hub = apply_placement(
        store,
        _CLAIM,
        Placement(action="new"),
        paper_ref_id=paper,
        role="establishes",
    )

    assert hub is not None
    assert _ref_tag(store, hub, "TAPROOT") == "claim"
    assert _edge(store, paper, hub) == "establishes"


def test_apply_placement_new_contradicts_links_the_hubs(store: Any) -> None:
    """The judge's verdict files a non-blocking ``disputes`` open question,
    never the adjudication-only ``contradicts``
    (docs/backlog/disputes-edge-nonblocking-disagreement.md D3)."""
    existing = mint_hub(
        store,
        CanonicalClaim(
            sentence="Pd/C does NOT catalyze Suzuki coupling at RT.", scope={}
        ),
    )
    paper = seed_ref(store, title="Contra 2015", kind="paper")

    hub = apply_placement(
        store,
        _CLAIM,
        Placement(action="new_contradicts", contradicts_hub_ref_id=existing),
        paper_ref_id=paper,
    )

    assert hub is not None
    assert hub != existing
    assert _edge(store, paper, hub) == "corroborates"  # paper supports the new claim
    assert _edge(store, hub, existing) == "disputes"  # hub <-> hub open question


# ── link_claims — the claim→claim advisory write door (migration 0100) ──


def test_link_claims_writes_a_refines_edge(store: Any) -> None:
    original = mint_hub(store, _CLAIM)
    sharper = mint_hub(store, _SHARPER_CLAIM)

    wrote = link_claims(store, from_hub_ref_id=sharper, to_hub_ref_id=original)

    assert wrote is True
    # Directed sharper -> original; no auto-mirror.
    assert _edge(store, sharper, original) == "refines"
    assert _edge(store, original, sharper) is None


def test_link_claims_is_idempotent(store: Any) -> None:
    original = mint_hub(store, _CLAIM)
    sharper = mint_hub(store, _SHARPER_CLAIM)

    assert link_claims(store, from_hub_ref_id=sharper, to_hub_ref_id=original) is True
    # Re-running the same authoring step writes nothing and reports it.
    assert link_claims(store, from_hub_ref_id=sharper, to_hub_ref_id=original) is False

    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'refines'",
            (sharper, original),
        ).fetchone()[0]
    assert n == 1


def test_link_claims_rejects_self_link(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    with pytest.raises(BadInput):
        link_claims(store, from_hub_ref_id=hub, to_hub_ref_id=hub)


def test_link_claims_writes_a_disputes_edge(store: Any) -> None:
    """``disputes`` (docs/backlog/disputes-edge-nonblocking-disagreement.md
    D3/D4) is a non-blocking open question between two claim hubs, filed
    through the same door as ``refines``/``conjunct-of``."""
    a = mint_hub(store, _CLAIM)
    b = mint_hub(store, _SHARPER_CLAIM)

    wrote = link_claims(store, from_hub_ref_id=a, to_hub_ref_id=b, relation="disputes")

    assert wrote is True
    assert _edge(store, a, b) == "disputes"
    assert _edge(store, b, a) is None  # directed, no auto-mirror


def test_link_claims_rejects_unknown_relation(store: Any) -> None:
    original = mint_hub(store, _CLAIM)
    sharper = mint_hub(store, _SHARPER_CLAIM)
    with pytest.raises(BadInput):
        link_claims(
            store,
            from_hub_ref_id=sharper,
            to_hub_ref_id=original,
            relation="related-to",  # not a claim-link relation
        )


# ── link_claims — the claim→claim advisory conjunct-of edge (migration 0126) ──


def test_link_claims_writes_a_conjunct_of_edge(store: Any) -> None:
    composite = mint_hub(store, _COMPOSITE_CLAIM)
    atom = mint_hub(store, _ATOM_CLAIM)

    wrote = link_claims(
        store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
    )

    assert wrote is True
    # Directed atom -> composite; no auto-mirror.
    assert _edge(store, atom, composite) == "conjunct-of"
    assert _edge(store, composite, atom) is None


def test_link_claims_conjunct_of_is_idempotent(store: Any) -> None:
    composite = mint_hub(store, _COMPOSITE_CLAIM)
    atom = mint_hub(store, _ATOM_CLAIM)

    assert (
        link_claims(
            store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
        )
        is True
    )
    # Re-running the same authoring step writes nothing and reports it.
    assert (
        link_claims(
            store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
        )
        is False
    )

    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'conjunct-of'",
            (atom, composite),
        ).fetchone()[0]
    assert n == 1


def test_link_claims_rejects_non_hub_endpoints(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    paper = seed_ref(store, title="Not a hub", kind="paper")

    # `from` is not a claim hub.
    with pytest.raises(BadInput):
        link_claims(store, from_hub_ref_id=paper, to_hub_ref_id=hub)
    # `to` is not a claim hub.
    with pytest.raises(BadInput):
        link_claims(store, from_hub_ref_id=hub, to_hub_ref_id=paper)


def test_apply_placement_needs_review_files_todo_and_attaches_nothing(
    store: Any,
) -> None:
    hub = mint_hub(store, _CLAIM)
    paper = seed_ref(store, title="Risky 2020", kind="paper")
    captured: list[tuple[CanonicalClaim, Placement]] = []

    placement = Placement(
        action="needs_review", hub_ref_id=hub, reason="low-confidence same"
    )
    out = apply_placement(
        store,
        _CLAIM,
        placement,
        paper_ref_id=paper,
        todo_fn=lambda claim, pl: captured.append((claim, pl)),
    )

    assert out is None
    assert captured == [(_CLAIM, placement)]
    assert _edge(store, paper, hub) is None  # nothing attached


# ── apply_placement — composite downgrade (step 2) ───────────────────────


def test_apply_placement_attach_to_composite_downgrades_to_needs_review(
    store: Any,
) -> None:
    composite = mint_hub(store, _COMPOSITE_CLAIM)
    atom = mint_hub(store, _ATOM_CLAIM)
    link_claims(
        store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
    )
    paper = seed_ref(store, title="Late-arriving 2021", kind="paper")
    captured: list[tuple[CanonicalClaim, Placement]] = []

    placement = Placement(action="attach", hub_ref_id=composite)
    out = apply_placement(
        store,
        _COMPOSITE_CLAIM,
        placement,
        paper_ref_id=paper,
        todo_fn=lambda claim, pl: captured.append((claim, pl)),
    )

    assert out is None
    assert captured == [(_COMPOSITE_CLAIM, placement)]
    # Nothing attached to the composite -- the downgrade never reaches
    # attach_evidence.
    assert _edge(store, paper, composite) is None


def test_apply_placement_attach_to_composite_logs_without_todo_fn(store: Any) -> None:
    """No ``todo_fn`` -- the downgrade still returns ``None`` and attaches
    nothing (mirrors the plain needs_review no-todo_fn path)."""
    composite = mint_hub(store, _COMPOSITE_CLAIM)
    atom = mint_hub(store, _ATOM_CLAIM)
    link_claims(
        store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
    )
    paper = seed_ref(store, title="No-todo 2021", kind="paper")

    out = apply_placement(
        store,
        _COMPOSITE_CLAIM,
        Placement(action="attach", hub_ref_id=composite),
        paper_ref_id=paper,
    )

    assert out is None
    assert _edge(store, paper, composite) is None


# ── attach_evidence — composite hubs hold no direct evidence (step 3) ───


def test_attach_evidence_rejects_composite_target(store: Any) -> None:
    composite = mint_hub(store, _COMPOSITE_CLAIM)
    atom = mint_hub(store, _ATOM_CLAIM)
    link_claims(
        store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
    )
    paper = seed_ref(store, title="Direct-to-composite 2022", kind="paper")

    with pytest.raises(BadInput, match="composite"):
        attach_evidence(
            store, hub_ref_id=composite, paper_ref_id=paper, role="corroborates"
        )
    # Nothing was written on the rejected attempt.
    assert _edge(store, paper, composite) is None


def test_attach_evidence_still_accepts_the_atom(store: Any) -> None:
    """The guard is composite-specific -- attaching to the plain atom hub
    (no inbound ``conjunct-of``) is untouched."""
    composite = mint_hub(store, _COMPOSITE_CLAIM)
    atom = mint_hub(store, _ATOM_CLAIM)
    link_claims(
        store, from_hub_ref_id=atom, to_hub_ref_id=composite, relation="conjunct-of"
    )
    paper = seed_ref(store, title="Atom-targeted 2022", kind="paper")

    attach_evidence(store, hub_ref_id=atom, paper_ref_id=paper, role="corroborates")

    assert _edge(store, paper, atom) == "corroborates"


# ── apply_extraction — the decomposition orchestrator (step 2 + step 8) ─


def test_apply_extraction_mints_atoms_and_composite_with_conjunct_links(
    store: Any,
) -> None:
    paper = seed_ref(store, title="Origin 2020", kind="paper")
    not_claims = (
        NotClaim(text="enable next-generation technologies", reason="forward-looking"),
    )

    outcome = apply_extraction(
        store,
        atoms=[
            (_ATOM_CLAIM, Placement(action="new")),
            (_ATOM_CLAIM_2, Placement(action="new")),
        ],
        composite=(_COMPOSITE_CLAIM, Placement(action="new")),
        not_claims=not_claims,
        paper_ref_id=paper,
        role="establishes",
    )

    assert isinstance(outcome, ExtractionOutcome)
    assert len(outcome.atom_hub_ids) == 2
    assert outcome.composite_hub_id is not None
    assert outcome.composite_hub_id not in outcome.atom_hub_ids

    # Evidence lands on every atom, never on the composite (step 3).
    for atom_hub in outcome.atom_hub_ids:
        assert _edge(store, paper, atom_hub) == "establishes"
    assert _edge(store, paper, outcome.composite_hub_id) is None

    # One conjunct-of edge per atom, atom -> composite.
    for atom_hub in outcome.atom_hub_ids:
        assert _edge(store, atom_hub, outcome.composite_hub_id) == "conjunct-of"

    # The not_claims memo landed on the composite, sha-keyed.
    composite_ref = store.get_ref(kind="finding", id=outcome.composite_hub_id)
    memo = (composite_ref.meta or {}).get("taproot_not_claims") or {}
    assert len(memo) == 1
    entry = next(iter(memo.values()))
    assert entry["text"] == "enable next-generation technologies"
    assert entry["reason"] == "forward-looking"
    assert "at" in entry


@pytest.mark.parametrize("source", ["model", "coerced", None])
def test_apply_extraction_stamps_composite_source_on_minted_composite(
    store: Any, source: str | None
) -> None:
    """``composite_source`` lands in the minted composite hub's meta (and
    only there -- atom hubs stay unmarked); None writes no key."""
    paper = seed_ref(store, title=f"Provenance {source}", kind="paper")
    outcome = apply_extraction(
        store,
        atoms=[
            (_ATOM_CLAIM, Placement(action="new")),
            (_ATOM_CLAIM_2, Placement(action="new")),
        ],
        composite=(_COMPOSITE_CLAIM, Placement(action="new")),
        paper_ref_id=paper,
        composite_source=source,
    )
    assert outcome.composite_hub_id is not None
    composite_ref = store.get_ref(kind="finding", id=outcome.composite_hub_id)
    meta = composite_ref.meta or {}
    if source is None:
        assert "composite_source" not in meta
    else:
        assert meta["composite_source"] == source
    for atom_hub in outcome.atom_hub_ids:
        atom_ref = store.get_ref(kind="finding", id=atom_hub)
        assert "composite_source" not in (atom_ref.meta or {})


def test_apply_extraction_needs_review_atom_contributes_no_link(store: Any) -> None:
    paper = seed_ref(store, title="Risky 2023", kind="paper")
    captured: list[tuple[CanonicalClaim, Placement]] = []

    outcome = apply_extraction(
        store,
        atoms=[
            (
                _ATOM_CLAIM,
                Placement(action="needs_review", reason="low-confidence same"),
            ),
            (_ATOM_CLAIM_2, Placement(action="new")),
        ],
        composite=(_COMPOSITE_CLAIM, Placement(action="new")),
        paper_ref_id=paper,
        todo_fn=lambda claim, pl: captured.append((claim, pl)),
    )

    # Only the placed ("new") atom contributes a hub id.
    assert len(outcome.atom_hub_ids) == 1
    assert len(captured) == 1
    assert outcome.composite_hub_id is not None

    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE dst_ref_id = %s "
            "AND relation = 'conjunct-of'",
            (outcome.composite_hub_id,),
        ).fetchone()[0]
    assert n == 1


def test_apply_extraction_is_idempotent_on_rerun(store: Any) -> None:
    """A re-run over the same passage — atoms/composite now placed as
    ``attach`` (the canonicalizer having found the just-minted hubs) —
    converges on the same hub ids and writes no duplicate edges."""
    paper1 = seed_ref(store, title="First-pass 2020", kind="paper")
    paper2 = seed_ref(store, title="Second-pass 2020", kind="paper")
    not_claims = (NotClaim(text="a rejected fragment", reason="vague"),)

    first = apply_extraction(
        store,
        atoms=[(_ATOM_CLAIM, Placement(action="new"))],
        composite=(_COMPOSITE_CLAIM, Placement(action="new")),
        not_claims=not_claims,
        paper_ref_id=paper1,
    )

    second = apply_extraction(
        store,
        atoms=[
            (
                _ATOM_CLAIM,
                Placement(action="attach", hub_ref_id=first.atom_hub_ids[0]),
            )
        ],
        composite=(
            _COMPOSITE_CLAIM,
            Placement(action="attach", hub_ref_id=first.composite_hub_id),
        ),
        not_claims=not_claims,
        paper_ref_id=paper2,
    )

    assert second.atom_hub_ids == first.atom_hub_ids
    assert second.composite_hub_id == first.composite_hub_id

    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = %s AND dst_ref_id = %s "
            "AND relation = 'conjunct-of'",
            (first.atom_hub_ids[0], first.composite_hub_id),
        ).fetchone()[0]
    assert n == 1

    # The re-submitted identical not_claim hashes to the same sha -- no
    # duplicate memo entry.
    composite_ref = store.get_ref(kind="finding", id=first.composite_hub_id)
    memo = (composite_ref.meta or {}).get("taproot_not_claims") or {}
    assert len(memo) == 1


def test_apply_extraction_merges_not_claims_memo_on_converge(store: Any) -> None:
    """A converging (``attach``) pass with a partly-overlapping
    ``not_claims`` set appends the new fragment and leaves the existing
    entry untouched -- non-destructive merge, sha-deduped."""
    paper1 = seed_ref(store, title="First-fragment 2020", kind="paper")
    paper2 = seed_ref(store, title="Second-fragment 2021", kind="paper")
    nc1 = NotClaim(text="fragment one", reason="vague")
    nc2 = NotClaim(text="fragment two", reason="forward-looking")

    first = apply_extraction(
        store,
        atoms=[(_ATOM_CLAIM, Placement(action="new"))],
        composite=(_COMPOSITE_CLAIM, Placement(action="new")),
        not_claims=(nc1,),
        paper_ref_id=paper1,
    )

    second = apply_extraction(
        store,
        atoms=[
            (
                _ATOM_CLAIM,
                Placement(action="attach", hub_ref_id=first.atom_hub_ids[0]),
            )
        ],
        composite=(
            _COMPOSITE_CLAIM,
            Placement(action="attach", hub_ref_id=first.composite_hub_id),
        ),
        not_claims=(nc1, nc2),
        paper_ref_id=paper2,
    )

    assert second.composite_hub_id == first.composite_hub_id
    composite_ref = store.get_ref(kind="finding", id=first.composite_hub_id)
    memo = (composite_ref.meta or {}).get("taproot_not_claims") or {}
    assert len(memo) == 2
    texts = {entry["text"] for entry in memo.values()}
    assert texts == {"fragment one", "fragment two"}


def test_apply_extraction_without_composite_mints_only_the_atom(store: Any) -> None:
    """An already-atomic extraction (no composite -- canon's degenerate-
    fold invariant) mints the atom alone; no conjunct-of link, no memo."""
    paper = seed_ref(store, title="Atomic-only 2020", kind="paper")

    outcome = apply_extraction(
        store,
        atoms=[(_ATOM_CLAIM, Placement(action="new"))],
        composite=None,
        paper_ref_id=paper,
    )

    assert len(outcome.atom_hub_ids) == 1
    assert outcome.composite_hub_id is None
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE src_ref_id = %s "
            "AND relation = 'conjunct-of'",
            (outcome.atom_hub_ids[0],),
        ).fetchone()[0]
    assert n == 0


# ── merge_hubs — the merge door (docs/backlog/claim-hub-merge-door.md) ──


def _live_links(
    store: Any, *, src: int | None = None, dst: int | None = None
) -> list[Any]:
    """Every live ``links`` row touching ``src`` and/or ``dst`` -- a raw
    SQL peek (rather than :meth:`Store.links_for`) so a test can see the
    full row shape (``link_id``, chunk endpoints) and count exactly what
    ``merge_hubs`` did or didn't drop/repoint."""
    clauses, params = [], []
    if src is not None:
        clauses.append("src_ref_id = %s")
        params.append(src)
    if dst is not None:
        clauses.append("dst_ref_id = %s")
        params.append(dst)
    assert clauses, "_live_links needs at least one of src/dst"
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT link_id, src_ref_id, src_chunk_id, dst_ref_id, dst_chunk_id, "
            "relation FROM links WHERE " + " AND ".join(clauses),
            params,
        ).fetchall()
    return list(rows)


def _mark_nanopub_state(store: Any, ref_id: int, state: str) -> None:
    with store.pool.connection() as conn:
        conn.execute(
            "INSERT INTO nanopub_publish (claim_ref_id, state) VALUES (%s, %s)",
            (ref_id, state),
        )
        conn.commit()


def test_merge_hubs_repoints_a_plain_evidence_edge(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")
    attach_evidence(store, hub_ref_id=loser, paper_ref_id=paper, role="corroborates")

    plan = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    assert not plan.already_merged
    assert plan.can_merge
    assert [e.action for e in plan.edges if e.relation == "corroborates"] == ["repoint"]
    assert _edge(store, paper, loser) is None
    assert _edge(store, paper, winner) == "corroborates"
    with store.pool.connection() as conn:
        retired_at = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (loser,)
        ).fetchone()[0]
    assert retired_at is not None
    assert _edge(store, loser, winner) == MERGE_COLLAPSE_RELATION


def test_merge_hubs_dedups_a_collision_with_the_winners_existing_edge(
    store: Any,
) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")
    # Same paper, same role, ref-level (no chunk) on BOTH hubs.
    attach_evidence(store, hub_ref_id=loser, paper_ref_id=paper, role="corroborates")
    attach_evidence(store, hub_ref_id=winner, paper_ref_id=paper, role="corroborates")
    winner_link_id = _live_links(store, src=paper, dst=winner)[0][0]

    plan = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    dropped = [e for e in plan.edges if e.relation == "corroborates"]
    assert len(dropped) == 1
    assert dropped[0].action == "drop_redundant"
    assert dropped[0].duplicate_of_link_id == winner_link_id
    # Exactly ONE corroborates edge survives from paper -> winner.
    survivors = _live_links(store, src=paper, dst=winner)
    assert len(survivors) == 1
    assert survivors[0][0] == winner_link_id


def test_merge_hubs_preserves_distinct_chunk_grounded_cites(store: Any) -> None:
    """Two ``cites`` edges from DIFFERENT draft chunks are NOT redundant --
    both must survive the merge (docs/backlog/claim-hub-merge-door.md
    requirement 2)."""
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    draft = seed_ref(store, title="draft citing the loser twice", kind="draft")
    seed_chunk(store, ref_id=draft, ord=0, text="paragraph one cites the claim")
    seed_chunk(store, ref_id=draft, ord=1, text="paragraph two also cites the claim")
    store.add_link(src_ref_id=draft, src_pos=0, dst_ref_id=loser, relation="cites")
    store.add_link(src_ref_id=draft, src_pos=1, dst_ref_id=loser, relation="cites")

    plan = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    cite_edges = [e for e in plan.edges if e.relation == "cites"]
    assert len(cite_edges) == 2
    assert all(e.action == "repoint" for e in cite_edges)
    survivors = _live_links(store, src=draft, dst=winner)
    assert len(survivors) == 2
    assert len({row[2] for row in survivors}) == 2  # two distinct src_chunk_id
    assert _live_links(store, src=draft, dst=loser) == []


def test_merge_hubs_drops_a_direct_self_loop(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    store.add_link(src_ref_id=loser, dst_ref_id=winner, relation="contradicts")

    plan = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    self_loops = [e for e in plan.edges if e.relation == "contradicts"]
    assert len(self_loops) == 1
    assert self_loops[0].action == "drop_self_loop"
    assert _live_links(store, src=winner, dst=winner) == []
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE relation = 'contradicts'"
        ).fetchone()[0]
    assert n == 0


def test_merge_hubs_refuses_when_either_side_is_past_candidate(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    _mark_nanopub_state(store, loser, "reviewed")

    with pytest.raises(BadInput, match="reviewed"):
        merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    # Nothing moved -- the refusal is raised before any write.
    with store.pool.connection() as conn:
        retired_at = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (loser,)
        ).fetchone()[0]
    assert retired_at is None

    # A dry run reports the SAME refusal instead of raising.
    plan = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner, dry_run=True)
    assert plan.can_merge is False
    assert "reviewed" in (plan.block_reason or "")


def _draft_chunk_text(store: Any, chunk_id: int) -> str:
    with store.pool.connection() as conn:
        return conn.execute(
            "SELECT text FROM chunks WHERE chunk_id = %s", (chunk_id,)
        ).fetchone()[0]


def test_merge_hubs_repoints_loser_cites_in_draft_prose(store: Any) -> None:
    """gr265228: live draft chunks citing the loser are rewritten to the
    winner (collapsing a doubled winner cite) with an `edited` event; the
    dry run reports them and writes nothing. gr782142: pre-existing
    winner duplicates also collapse within adjacent citation groups."""
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    ref, _title = store.drafts.create_draft(name="citedraft", title="Cite draft")
    plain = store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text=f"Claim [fi{loser}] stands.",
        at={"last": True},
    )[0]
    doubled = store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text=f"Both [fi{loser}][fi{winner}] agree; see also [fi{winner}, fi{winner}].",
        at={"last": True},
    )[0]
    untouched = store.drafts.add_chunks(
        ref_id=ref.id,
        chunk_kind="paragraph",
        text=f"Other claim [fi{winner}] only.",
        at={"last": True},
    )[0]

    dry = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner, dry_run=True)
    assert dry.can_merge
    assert sorted(r.chunk_id for r in dry.cite_rewrites) == sorted(
        [plain.chunk_id, doubled.chunk_id]
    )
    assert _draft_chunk_text(store, plain.chunk_id) == f"Claim [fi{loser}] stands."

    plan = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    assert len(plan.cite_rewrites) == 2
    assert _draft_chunk_text(store, plain.chunk_id) == f"Claim [fi{winner}] stands."
    assert _draft_chunk_text(store, doubled.chunk_id) == (
        f"Both [fi{winner}] agree; see also [fi{winner}]."
    )
    assert _draft_chunk_text(store, untouched.chunk_id) == (
        f"Other claim [fi{winner}] only."
    )
    with store.pool.connection() as conn:
        n_events = conn.execute(
            "SELECT count(*) FROM chunk_events WHERE event_kind = 'edited' "
            "AND source->>'tool' = 'taproot-merge' AND chunk_id = ANY(%s)",
            ([plain.chunk_id, doubled.chunk_id],),
        ).fetchone()[0]
        retired_at = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (loser,)
        ).fetchone()[0]
    assert n_events == 2
    assert retired_at is not None


def test_rewrite_fi_cites_collapses_only_winner_runs() -> None:
    from precis.taproot.hub import rewrite_fi_cites

    assert rewrite_fi_cites("a [fi1] b [fi1]", 1, 2) == "a [fi2] b [fi2]"
    assert rewrite_fi_cites("[fi1][fi2] [fi3]", 1, 2) == "[fi2] [fi3]"
    assert rewrite_fi_cites("[fi2, fi2]", 1, 2) == "[fi2]"
    assert rewrite_fi_cites("[fi1, fi2][fi2]", 1, 2) == "[fi2]"
    assert rewrite_fi_cites("[fi10]", 1, 2) == "[fi10]"
    assert rewrite_fi_cites("[fi1][fi2, pa3]", 1, 2) == "[fi2, pa3]"
    assert rewrite_fi_cites("[fi2, pa3] [fi1]", 1, 2) == "[fi2, pa3]"
    assert rewrite_fi_cites("[fi1, pa3][fi2, pa4]", 1, 2) == "[fi2, pa3][pa4]"
    assert rewrite_fi_cites("[fi1] [fi2, note]", 1, 2) == "[fi2] [fi2, note]"
    assert rewrite_fi_cites("[fi1] [note] [fi2]", 1, 2) == "[fi2] [note] [fi2]"
    assert rewrite_fi_cites("[fi1; pa3] [pa4 and fi2 or pa5]", 1, 2) == (
        "[fi2; pa3] [pa4 or pa5]"
    )
    assert rewrite_fi_cites(
        "Earlier [pa3]\n\n[fi1] [fi2, pa4] supports this.", 1, 2
    ) == ("Earlier [pa3]\n\n[fi2, pa4] supports this.")
    assert rewrite_fi_cites("[fi1]\r\n \t\r\n[fi2]", 1, 2) == "[fi2]\r\n \t\r\n[fi2]"
    assert rewrite_fi_cites("[fi1]\n[fi2]", 1, 2) == "[fi2]"
    assert rewrite_fi_cites("Claim [fi1]  \n[fi2, pa3] supports it.", 1, 2) == (
        "Claim [fi2]  \n[fi2, pa3] supports it."
    )
    assert rewrite_fi_cites("Claim [fi1]\\\n[fi2] x", 1, 2) == "Claim [fi2]\\\n[fi2] x"


def test_merge_hubs_unknown_set_by_lists_valid_actors(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    unknown_actor: Any = "nobody-here"
    for dry in (True, False):
        with pytest.raises(BadInput, match="valid actors:.*agent") as ei:
            merge_hubs(
                store,
                loser_ref_id=loser,
                winner_ref_id=winner,
                set_by=unknown_actor,
                dry_run=dry,
            )
        assert "nobody-here" in str(ei.value.cause)
    assert _edge(store, loser, winner) is None


def test_merge_hubs_is_idempotent_on_rerun(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")
    attach_evidence(store, hub_ref_id=loser, paper_ref_id=paper, role="corroborates")

    first = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)
    assert not first.already_merged

    second = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)
    assert second.already_merged
    assert second.edges == []

    # Exactly one collapse edge, one evidence edge -- no double-move.
    assert len(_live_links(store, src=loser, dst=winner)) == 1
    assert len(_live_links(store, src=paper, dst=winner)) == 1


def test_merge_hubs_rejects_self_merge(store: Any) -> None:
    hub = mint_hub(store, _CLAIM)
    with pytest.raises(BadInput):
        merge_hubs(store, loser_ref_id=hub, winner_ref_id=hub)


def test_merge_hubs_dry_run_writes_nothing(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    paper = seed_ref(store, title="Collins 2006", kind="paper")
    attach_evidence(store, hub_ref_id=loser, paper_ref_id=paper, role="corroborates")

    plan = merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner, dry_run=True)

    assert any(e.action == "repoint" for e in plan.edges)
    assert _edge(store, paper, loser) == "corroborates"  # untouched
    assert _edge(store, paper, winner) is None
    with store.pool.connection() as conn:
        retired_at = conn.execute(
            "SELECT retired_at FROM refs WHERE ref_id = %s", (loser,)
        ).fetchone()[0]
    assert retired_at is None
    assert _edge(store, loser, winner) is None  # no collapse edge written


def test_merge_hubs_draft_cites_edge_follows_to_the_winner(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    draft = seed_ref(store, title="draft citing the loser", kind="draft")
    seed_chunk(store, ref_id=draft, ord=0, text="a paragraph citing the claim")
    store.add_link(src_ref_id=draft, src_pos=0, dst_ref_id=loser, relation="cites")

    merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    outbound = store.links_for(draft, direction="out", relation="cites")
    assert any(link.dst_ref_id == winner for link in outbound)
    assert not any(link.dst_ref_id == loser for link in outbound)


def test_merge_hubs_does_not_touch_the_winners_sentence_or_pub_id(store: Any) -> None:
    loser = mint_hub(store, _CLAIM)
    winner = mint_hub(store, _SHARPER_CLAIM)
    winner_pub_id_before = _pub_id(store, winner)
    winner_title_before = _finding_body(store, winner)

    merge_hubs(store, loser_ref_id=loser, winner_ref_id=winner)

    assert _pub_id(store, winner) == winner_pub_id_before
    assert _finding_body(store, winner) == winner_title_before


def test_human_rejected_ignores_the_judges_per_source_memo():
    from precis.taproot.hub import human_rejected

    memo = {
        "2882": {"at": "2026-10-01T19:55:18Z", "supports": "no", "contradicts": False},
        "4375": {
            "at": "2026-09-19T20:11:19Z",
            "via": "reground-judge",
            "supports": "no",
        },
    }
    assert human_rejected({"taproot_rejected": memo}) is False
    assert human_rejected({"taproot_rejected": {}}) is False
    assert human_rejected({}) is False
    assert human_rejected(None) is False
    # Anything that is not the judges' memo still blocks.
    assert human_rejected({"taproot_rejected": True}) is True
    assert human_rejected({"taproot_rejected": {"r123": "not supported"}}) is True


# ── explains — the causal-split claim→claim edge (migration 0203) ───────

#: "X because Y": the effect atom X and the mechanism atom Y (a distinct,
#: self-contained claim that names its own subject).
_EFFECT_CLAIM = CanonicalClaim(
    sentence="Nanoporous gold oxidizes CO at room temperature.",
    scope={"material": "nanoporous gold"},
)
_MECHANISM_CLAIM = CanonicalClaim(
    sentence=(
        "Undercoordinated surface gold atoms of nanoporous gold bind molecular "
        "oxygen strongly."
    ),
    scope={"material": "nanoporous gold"},
)
_CAUSAL_COMPOSITE = CanonicalClaim(
    sentence=(
        "Nanoporous gold oxidizes CO at room temperature because its "
        "undercoordinated surface gold atoms bind molecular oxygen strongly."
    ),
    scope={"material": "nanoporous gold"},
)


def test_explains_relation_is_seeded_directed_without_inverse(store: Any) -> None:
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT is_symmetric, inverse_slug FROM relations WHERE slug = 'explains'"
        ).fetchone()
    assert row == (False, None)


def test_link_claims_writes_an_explains_edge_mechanism_to_effect(store: Any) -> None:
    effect = mint_hub(store, _EFFECT_CLAIM)
    mechanism = mint_hub(store, _MECHANISM_CLAIM)

    wrote = link_claims(
        store, from_hub_ref_id=mechanism, to_hub_ref_id=effect, relation="explains"
    )

    assert wrote is True
    # Directed explaining -> explained; no auto-mirror, no inverse row.
    assert _edge(store, mechanism, effect) == "explains"
    assert _edge(store, effect, mechanism) is None
    # Idempotent on a re-run.
    assert (
        link_claims(
            store, from_hub_ref_id=mechanism, to_hub_ref_id=effect, relation="explains"
        )
        is False
    )


def test_link_claims_explains_rejects_self_and_non_hub_endpoints(store: Any) -> None:
    hub = mint_hub(store, _EFFECT_CLAIM)
    paper = seed_ref(store, title="Not a hub", kind="paper")
    with pytest.raises(BadInput):
        link_claims(store, from_hub_ref_id=hub, to_hub_ref_id=hub, relation="explains")
    with pytest.raises(BadInput):
        link_claims(
            store, from_hub_ref_id=paper, to_hub_ref_id=hub, relation="explains"
        )
    with pytest.raises(BadInput):
        link_claims(
            store, from_hub_ref_id=hub, to_hub_ref_id=paper, relation="explains"
        )


def test_link_claims_explains_refuses_to_close_a_cycle(store: Any) -> None:
    effect = mint_hub(store, _EFFECT_CLAIM)
    mechanism = mint_hub(store, _MECHANISM_CLAIM)
    root = mint_hub(store, _ATOM_CLAIM)
    link_claims(
        store, from_hub_ref_id=mechanism, to_hub_ref_id=effect, relation="explains"
    )
    link_claims(
        store, from_hub_ref_id=root, to_hub_ref_id=mechanism, relation="explains"
    )

    # direct reverse
    with pytest.raises(BadInput, match="cycle"):
        link_claims(
            store, from_hub_ref_id=effect, to_hub_ref_id=mechanism, relation="explains"
        )
    # through the chain root -> mechanism -> effect
    with pytest.raises(BadInput, match="cycle"):
        link_claims(
            store, from_hub_ref_id=effect, to_hub_ref_id=root, relation="explains"
        )
    assert _edge(store, effect, mechanism) is None
    assert _edge(store, effect, root) is None
    # a transitive shortcut in the SAME direction is not a cycle
    assert (
        link_claims(
            store, from_hub_ref_id=root, to_hub_ref_id=effect, relation="explains"
        )
        is True
    )


def _supporters(evidence: Any) -> list[int]:
    """Every supporting paper of a ``HubEvidence`` (originators + corroborators;
    a lone supporter is a sole derivative, not an originator)."""
    return [e.paper_ref_id for e in evidence.originators + evidence.corroborators]


def test_explains_carries_no_evidence_trust_or_composite_status(store: Any) -> None:
    """``explains`` is advisory structure only: the mechanism hub's paper
    evidence never reaches the explained hub through ``derive_evidence`` and
    the explained hub's trust label is the same with and without the edge; the
    edge makes neither endpoint a composite."""
    from precis.taproot.seniority import derive_evidence
    from precis.taproot.trust import claim_trust

    effect = mint_hub(store, _EFFECT_CLAIM)
    mechanism = mint_hub(store, _MECHANISM_CLAIM)
    paper = seed_ref(store, title="Gold mechanism 2021", kind="paper")
    attach_evidence(
        store,
        hub_ref_id=mechanism,
        paper_ref_id=paper,
        role="establishes",
        check_retraction=False,
    )
    effect_before = derive_evidence(store, effect)
    effect_trust_before = claim_trust(store, effect)
    mechanism_before = derive_evidence(store, mechanism)
    assert _supporters(mechanism_before) == [paper]
    assert _supporters(effect_before) == []

    link_claims(
        store, from_hub_ref_id=mechanism, to_hub_ref_id=effect, relation="explains"
    )

    effect_after = derive_evidence(store, effect)
    # the explaining hub is NOT a supporter of the explained hub, and its
    # paper is not evidence for it
    assert _supporters(effect_after) == []
    assert effect_after.contradictors == []
    assert effect_after.computed == []
    assert effect_after.grounding == []
    assert _edge(store, paper, effect) is None
    assert claim_trust(store, effect) == effect_trust_before
    # the explaining hub's own evidence is untouched
    assert _supporters(derive_evidence(store, mechanism)) == [paper]
    with store.pool.connection() as conn:
        assert _is_composite_hub(effect, conn=conn) is False
        assert _is_composite_hub(mechanism, conn=conn) is False


def test_link_claims_explains_cycle_guard_sees_the_callers_open_transaction(
    store: Any,
) -> None:
    """One transaction writing ``[[1, 0], [0, 1]]``: the second edge closes a
    cycle with the first, which is still uncommitted — the guard must read on
    the caller's connection to see it."""
    effect = mint_hub(store, _EFFECT_CLAIM)
    mechanism = mint_hub(store, _MECHANISM_CLAIM)

    with store.tx() as c:
        assert (
            link_claims(
                store,
                from_hub_ref_id=mechanism,
                to_hub_ref_id=effect,
                relation="explains",
                conn=c,
            )
            is True
        )
        with pytest.raises(BadInput, match="cycle"):
            link_claims(
                store,
                from_hub_ref_id=effect,
                to_hub_ref_id=mechanism,
                relation="explains",
                conn=c,
            )

    assert _edge(store, mechanism, effect) == "explains"
    assert _edge(store, effect, mechanism) is None


def test_apply_extraction_skips_a_pair_that_would_close_a_cycle_on_existing_hubs(
    store: Any,
) -> None:
    """Both atoms attach onto PRE-EXISTING hubs that already carry
    effect --explains--> mechanism (from an earlier source). This extraction's
    pair says mechanism --explains--> effect: refused, counted, logged, and
    the old edge stands."""
    paper = seed_ref(store, title="Reversed 2022", kind="paper")
    effect_hub = mint_hub(store, _EFFECT_CLAIM)
    mechanism_hub = mint_hub(store, _MECHANISM_CLAIM)
    link_claims(
        store,
        from_hub_ref_id=effect_hub,
        to_hub_ref_id=mechanism_hub,
        relation="explains",
    )

    outcome = apply_extraction(
        store,
        atoms=[
            (_EFFECT_CLAIM, Placement(action="attach", hub_ref_id=effect_hub)),
            (_MECHANISM_CLAIM, Placement(action="attach", hub_ref_id=mechanism_hub)),
        ],
        composite=None,
        explains=((1, 0),),
        origin="dc42",
        paper_ref_id=paper,
    )

    assert outcome.atom_hub_ids == [effect_hub, mechanism_hub]
    assert outcome.explains_written == 0
    assert outcome.explains_skipped == 1
    assert _edge(store, effect_hub, mechanism_hub) == "explains"
    assert _edge(store, mechanism_hub, effect_hub) is None


def test_apply_extraction_mints_the_explains_edge_between_atom_hubs(
    store: Any,
) -> None:
    paper = seed_ref(store, title="Origin 2020", kind="paper")

    outcome = apply_extraction(
        store,
        atoms=[
            (_EFFECT_CLAIM, Placement(action="new")),
            (_MECHANISM_CLAIM, Placement(action="new")),
        ],
        composite=(_CAUSAL_COMPOSITE, Placement(action="new")),
        explains=((1, 0),),
        paper_ref_id=paper,
        role="establishes",
    )

    effect_hub, mechanism_hub = outcome.atom_hub_ids
    assert (outcome.explains_written, outcome.explains_skipped) == (1, 0)
    assert outcome.composite_hub_id is not None
    # both atoms are conjunct-of parts of the composite ...
    assert _edge(store, effect_hub, outcome.composite_hub_id) == "conjunct-of"
    assert _edge(store, mechanism_hub, outcome.composite_hub_id) == "conjunct-of"
    # ... and explains carries the mechanism -> effect structure between them.
    assert _edge(store, mechanism_hub, effect_hub) == "explains"
    assert _edge(store, effect_hub, mechanism_hub) is None

    # Idempotent: a re-run attaches to the same hubs and writes no second edge.
    again = apply_extraction(
        store,
        atoms=[
            (_EFFECT_CLAIM, Placement(action="attach", hub_ref_id=effect_hub)),
            (_MECHANISM_CLAIM, Placement(action="attach", hub_ref_id=mechanism_hub)),
        ],
        composite=(
            _CAUSAL_COMPOSITE,
            Placement(action="attach", hub_ref_id=outcome.composite_hub_id),
        ),
        explains=((1, 0),),
        paper_ref_id=paper,
    )
    assert again.atom_hub_ids == outcome.atom_hub_ids
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE relation = 'explains' "
            "AND src_ref_id = %s AND dst_ref_id = %s",
            (mechanism_hub, effect_hub),
        ).fetchone()[0]
    assert n == 1


def test_apply_extraction_skips_unwritable_explains_pairs(store: Any) -> None:
    """Out-of-range / self / not-placed / same-hub / cyclic pairs are
    skipped (the migration gate is what holds a bad extraction); the valid
    pair in the same call still lands and nothing raises."""
    paper = seed_ref(store, title="Skips 2020", kind="paper")

    outcome = apply_extraction(
        store,
        atoms=[
            (_EFFECT_CLAIM, Placement(action="new")),
            (_MECHANISM_CLAIM, Placement(action="new")),
            (_ATOM_CLAIM, Placement(action="needs_review", reason="risky")),
        ],
        composite=(_CAUSAL_COMPOSITE, Placement(action="new")),
        explains=((9, 0), (1, 1), (2, 0), (0, 2), (-1, 0), (1, 0), (0, 1)),
        paper_ref_id=paper,
        todo_fn=lambda claim, pl: None,
    )

    effect_hub, mechanism_hub = outcome.atom_hub_ids
    assert (outcome.explains_written, outcome.explains_skipped) == (1, 6)
    assert _edge(store, mechanism_hub, effect_hub) == "explains"
    # the closing (0, 1) pair was refused by the cycle guard, not written
    assert _edge(store, effect_hub, mechanism_hub) is None
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE relation = 'explains' "
            "AND src_ref_id IN (%s, %s)",
            (effect_hub, mechanism_hub),
        ).fetchone()[0]
    assert n == 1


def test_apply_extraction_two_atoms_converging_on_one_hub_write_no_explains(
    store: Any,
) -> None:
    paper = seed_ref(store, title="Same hub 2020", kind="paper")
    hub = mint_hub(store, _EFFECT_CLAIM)

    outcome = apply_extraction(
        store,
        atoms=[
            (_EFFECT_CLAIM, Placement(action="attach", hub_ref_id=hub)),
            (_MECHANISM_CLAIM, Placement(action="attach", hub_ref_id=hub)),
        ],
        composite=None,
        explains=((1, 0),),
        paper_ref_id=paper,
    )

    assert outcome.atom_hub_ids == [hub, hub]
    with store.pool.connection() as conn:
        n = conn.execute(
            "SELECT count(*) FROM links WHERE relation = 'explains'"
        ).fetchone()[0]
    assert n == 0
