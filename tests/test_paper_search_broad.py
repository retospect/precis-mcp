"""Handler-level broad retrieval — ``PaperHandler.search(queries=,
answers=, per_paper=)``.

Covers the code-review fixes on the broad path: the steering trailer
never advertises ``page=`` (the verb refuses it — gr634204), the
per-chunk drill hint echoes the broad knobs (a bare follow-up would run
the single-leg path — a different ordering), the handler re-enforces
the MCP leg caps (the agentic tier calls it directly), all broad embeds
go through ONE batch call (no serial per-text embeds, no double-embed
of ``q``), and a *raising* embedder degrades the broad search to its
lexical legs instead of escaping as a 500.
"""

from __future__ import annotations

from typing import Any

import pytest

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.errors import BadInput
from precis.handlers.paper import PaperHandler
from precis.store import ChunkInsert, Store

_BLOCKS_A = [
    "Single-atom copper boosts nitrate to ammonia selectivity.",
    "Nitrate to ammonia conversion rises on isolated copper sites.",
    "Hydrogen evolution competes with nitrate to ammonia pathways.",
]
_BLOCKS_B = [
    "Isolated Cu sites raise nitrate to ammonia faradaic efficiency.",
    "Nitrate to ammonia selectivity depends on Cu coordination.",
    "A nitrate to ammonia study of copper single-atom catalysts.",
]


def _seed(store: Store, *, slug: str, blocks: list[str], embed: bool = True) -> int:
    ref = store.insert_ref(kind="paper", slug=slug, title=slug)
    e = MockEmbedder(dim=1024)
    rows = [
        ChunkInsert(ord=i, text=t, embedding=(e.embed_one(t) if embed else None))
        for i, t in enumerate(blocks)
    ]
    store.chunks.insert_chunks(ref.id, rows)
    return ref.id


def _handler(store: Store, embedder: object | None = None) -> PaperHandler:
    emb: Any = embedder
    return PaperHandler(hub=Hub(store=store, embedder=emb))


class CountingEmbedder(MockEmbedder):
    """MockEmbedder that records batch vs per-text embed calls.

    ``embed`` bypasses the instance's ``embed_one`` so a batch call is
    recorded exactly once and never inflates ``one_calls``.
    """

    def __init__(self) -> None:
        super().__init__(dim=1024)
        self.batch_calls: list[list[str]] = []
        self.one_calls: list[str] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.batch_calls.append(list(texts))
        return [MockEmbedder.embed_one(self, t) for t in texts]

    def embed_one(self, text: str) -> list[float]:
        self.one_calls.append(text)
        return MockEmbedder.embed_one(self, text)


class BoomEmbedder:
    """Embedder whose every call raises — the down-backend case."""

    dim = 1024
    model = "boom"

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embedder down")

    def embed_one(self, text: str) -> list[float]:
        raise RuntimeError("embedder down")


# ── (a) steering trailer: no page=, drill hint echoes the broad knobs ──


def test_broad_steering_trailer_offers_no_page_continuation(store: Store) -> None:
    """gr634204: the trailer never advertises ``page=`` — the verb
    refuses it. What remains on a broad chunk-mode page is the steering
    rows (scope=, tightened q=)."""
    _seed(store, slug="brA", blocks=_BLOCKS_A)
    _seed(store, slug="brB", blocks=_BLOCKS_B)
    h = _handler(store, MockEmbedder(dim=1024))
    resp = h.search(
        q="nitrate ammonia",
        queries=["copper selectivity"],
        answers=["Isolated Cu sites raise ammonia faradaic efficiency."],
        # per_paper is a chunk-mode cap — the paper-row default already
        # shows one row each and rejects per_paper>1 alongside it.
        unique_per="chunk",
        per_paper=2,
        page_size=2,
    )
    body = resp.body
    # Headline: broad mode has no honest lexical total — no "of K".
    headline = body.splitlines()[0]
    assert " of " not in headline
    # No pageable continuation is advertised…
    assert '"page":' not in body
    # …the steering rows remain.
    assert "narrow to blocks inside" in body
    assert "<salient term>" in body


def test_broad_chunk_drill_hint_echoes_broad_params(store: Store) -> None:
    """The one same-search hint left on a broad paper-row page — the
    per-chunk drill — must repeat queries=/answers=, otherwise a caller
    following it lands on the single-leg ordering (a different ranking,
    not this search's chunk view). They are not core search params, so
    the hint carries them inside args={...}."""
    _seed(store, slug="brA", blocks=_BLOCKS_A)
    _seed(store, slug="brB", blocks=_BLOCKS_B)
    _seed(store, slug="brC", blocks=_BLOCKS_A)
    h = _handler(store, MockEmbedder(dim=1024))
    resp = h.search(
        q="nitrate ammonia",
        queries=["copper selectivity"],
        answers=["Isolated Cu sites raise ammonia faradaic efficiency."],
        page_size=2,
    )
    body = resp.body
    assert '"page":' not in body  # gr634204: the verb refuses page=
    assert '"unique_per": "chunk"' in body
    assert '"queries": ["copper selectivity"]' in body
    assert '"answers": [' in body


def test_plain_search_trailer_has_no_broad_echo(store: Store) -> None:
    _seed(store, slug="plA", blocks=_BLOCKS_A, embed=False)
    _seed(store, slug="plB", blocks=_BLOCKS_B, embed=False)
    h = _handler(store)
    resp = h.search(q="nitrate ammonia", page_size=2, unique_per="chunk")
    # gr634204: no pageable continuation at all…
    assert '"page":' not in resp.body
    # …and no broad-arg echo either. (NB "per_paper=2" not bare
    # "per_paper=" — the broad-retrieval discoverability hint legitimately
    # names the knobs.)
    assert '"queries": [' not in resp.body
    assert '"per_paper": 2' not in resp.body


# ── (b0) queries= alone is the same broad search (gr799613) ────────


def test_queries_alone_runs_the_broad_search(store: Store) -> None:
    """gr799613: ``queries=`` with no ``q=`` used to die on "requires
    q=" — but ``q`` is leg 0 of the fused set, so the first usable
    phrasing promotes to it and the rest fuse behind it."""
    _seed(store, slug="qaA", blocks=_BLOCKS_A)
    emb = CountingEmbedder()
    h = _handler(store, emb)
    resp = h.search(queries=["nitrate ammonia", "copper selectivity"], page_size=2)
    body = resp.body
    assert "requires q=" not in body
    assert "block hit" in body or "paper" in body.splitlines()[0]
    # One batch embed covers the promoted leg + the remaining rephrasing.
    assert emb.batch_calls == [["nitrate ammonia", "copper selectivity"]]
    assert emb.one_calls == []


def test_queries_alone_skips_blank_entries(store: Store) -> None:
    """A blank leading entry can't be a leg — the first *usable*
    phrasing promotes."""
    _seed(store, slug="qbA", blocks=_BLOCKS_A, embed=False)
    h = _handler(store)
    resp = h.search(queries=["  ", "nitrate ammonia"], mode="lexical")
    assert "requires q=" not in resp.body


def test_queries_alone_skips_star_entries(store: Store) -> None:
    """gr799613 review: a ``'*'`` list entry is the match-all spelling,
    folded to no-query like a blank (gr538071) — it neither takes the
    promoted slot nor rides as a leg, so the first real phrasing
    promotes and the search ranks."""
    _seed(store, slug="qsA", blocks=_BLOCKS_A, embed=False)
    h = _handler(store)
    resp = h.search(queries=["*", "nitrate ammonia"], mode="lexical")
    assert "requires q=" not in resp.body


def test_queries_all_star_still_refuses(store: Store) -> None:
    """An all-``'*'`` list carries no phrasing at all — the queryless
    refusal stands, same as an all-blank list."""
    h = _handler(store)
    with pytest.raises(BadInput, match="search requires q="):
        h.search(queries=["*"])


def test_handler_respects_dispatch_promotion_decision(store: Store) -> None:
    """gr799613 review: dispatch decides the bare-``queries=`` promotion
    once and carries the decision in as ``_paper_queries_decided`` — an
    omitted ``kind=`` that dispatch defaulted to ``paper`` arrives with
    the marker, and the handler must not re-decide and rank. Only
    markerless direct calls promote locally."""
    h = _handler(store)
    with pytest.raises(BadInput, match="search requires q="):
        h.search(queries=["nitrate ammonia"], _paper_queries_decided=True)


def test_good_true_queries_keeps_refusal(store: Store) -> None:
    """gr799613 review: ``good=True`` is the async deep-search campaign
    submit, not a ranked search — precis-search-help limits the
    bare-``queries=`` promotion to ranked search. Both handler promotion
    sites stand down on a campaign submit, so ``good=True`` with no
    ``q=`` keeps the campaign's own "requires q=" refusal instead of
    minting a coordinator job off a promoted leg."""
    h = _handler(store)
    with pytest.raises(BadInput, match="search requires q="):
        h.search(queries=["nitrate ammonia"], good=True)


def test_good_true_explicit_q_still_submits(store: Store) -> None:
    """The stand-down is only the bare-``queries=`` promotion — an
    explicit ``q=`` campaign with rephrasing legs is the shape
    ``submit_good_search`` takes, and it still runs."""
    _seed(store, slug="gqA", blocks=_BLOCKS_A)
    h = _handler(store)
    resp = h.search(q="nitrate ammonia", queries=["copper selectivity"], good=True)
    assert "deep search queued" in resp.body


def test_queries_alone_literal_verbatim_still_refuse(store: Store) -> None:
    """gr799613 review: ``mode='literal'``/``'verbatim'`` run a single-leg
    pass in ``search_chunks_multi`` and fuse nothing — the bare-
    ``queries=`` promotion must decline on those modes (both the
    keyword-navigation door and the general site), or the first phrasing
    would rank and the rest silently drop. The queryless refusal stands,
    same as before the promotion existed."""
    h = _handler(store)
    for mode in ("literal", "verbatim"):
        with pytest.raises(BadInput, match="search requires q="):
            h.search(queries=["nitrate ammonia", "copper selectivity"], mode=mode)


def test_queries_all_blank_still_refuses(store: Store) -> None:
    """Every entry blank carries no question at all — the original
    "requires q=" refusal stands."""
    h = _handler(store)
    with pytest.raises(BadInput, match="search requires q="):
        h.search(queries=["", "   "])


def test_answers_alone_still_refuses(store: Store) -> None:
    """``answers=`` (HyDE passages) alone is not a question — it still
    needs ``q=`` or ``queries=``."""
    h = _handler(store)
    with pytest.raises(BadInput, match="search requires q="):
        h.search(answers=["An ideal source would say copper."])


def test_queries_alone_over_cap_still_refuses(store: Store) -> None:
    """gr799613 review: the leg cap binds the caller's ``queries=``
    list — the promotion must not consume a leg before the check, or a
    nine-entry call would slip through as ``q`` + 8."""
    h = _handler(store)
    with pytest.raises(BadInput, match="queries= has 9 entries, max 8"):
        h.search(queries=[f"variant {i}" for i in range(9)])


@pytest.mark.parametrize("view", ["status", "ingest"])
def test_diagnostic_view_refuses_queries(store: Store, view: str) -> None:
    with pytest.raises(BadInput, match=rf"queries= cannot filter.*view='{view}'"):
        _handler(store).search(view=view, queries=["nitrate ammonia"])


def test_count_view_still_refuses_queries(store: Store) -> None:
    """gr799613 review: ``view='count'`` keeps its explicit
    ``queries=`` refusal — the promotion must not rename the leg to
    ``q`` before the view's unapplied-args gate sees it."""
    h = _handler(store)
    with pytest.raises(BadInput, match="queries=.*not applied"):
        h.search(view="count", queries=["nitrate ammonia"])


def test_byline_lookup_still_refuses_queries(store: Store) -> None:
    """Same discipline on the record lookup: ``title=`` + ``queries=``
    refuses naming ``queries=`` — not a promoted ``q``."""
    h = _handler(store)
    with pytest.raises(BadInput, match="'queries='"):
        h.search(title="nitrate ammonia", queries=["nitrate ammonia"])


def test_queries_alone_datasheet_keeps_queryless_refusal(store: Store) -> None:
    """gr799613 review: ``datasheet`` inherits ``PaperHandler.search`` —
    the bare-``queries=`` promotion is gated on ``kind == 'paper'``,
    so a queryless datasheet search keeps its "requires q=" refusal."""
    from precis.handlers.datasheet import DatasheetHandler

    h = DatasheetHandler(hub=Hub(store=store))
    with pytest.raises(BadInput, match="search requires q="):
        h.search(queries=["nitrate ammonia"])


def test_queries_alone_cfp_bound_keeps_listing_refusal(store: Store) -> None:
    """gr799613 review: a ``cfp`` search carrying an ingest/id bound
    delegates to ``PaperHandler.search`` — the promotion must not fire
    on that path either; the listing door keeps refusing ``queries=``."""
    from precis.handlers.cfp import CfpHandler

    h = CfpHandler(hub=Hub(store=store))
    with pytest.raises(BadInput, match="queries="):
        h.search(queries=["nitrate ammonia"], ingested_after="2020-01-01")


# ── (b) handler-level caps (agentic tier bypasses the MCP checks) ──


def test_handler_rejects_more_than_eight_queries(store: Store) -> None:
    h = _handler(store)
    with pytest.raises(BadInput, match="max 8"):
        h.search(q="x", queries=[f"variant {i}" for i in range(9)])


def test_handler_rejects_more_than_eight_answers(store: Store) -> None:
    h = _handler(store)
    with pytest.raises(BadInput, match="max 8"):
        h.search(q="x", answers=[f"passage {i}" for i in range(9)])


def test_handler_rejects_bool_per_paper(store: Store) -> None:
    # isinstance(True, int) is True — a bool must not sneak in as cap 1.
    h = _handler(store)
    with pytest.raises(BadInput, match="positive integer"):
        h.search(q="x", per_paper=True)


def test_handler_rejects_nonpositive_per_paper(store: Store) -> None:
    h = _handler(store)
    with pytest.raises(BadInput, match="positive integer"):
        h.search(q="x", per_paper=0)


# ── (c) one batched embed call; q embedded exactly once ────────────


def test_broad_embeds_all_texts_in_one_batch_call(store: Store) -> None:
    _seed(store, slug="emA", blocks=_BLOCKS_A)
    emb = CountingEmbedder()
    h = _handler(store, emb)
    q = "nitrate ammonia"
    h.search(
        q=q,
        queries=["copper selectivity"],
        answers=["Isolated Cu sites raise ammonia efficiency."],
        page_size=5,
    )
    assert len(emb.batch_calls) == 1  # exactly one embed round trip
    assert emb.one_calls == []  # no serial per-text embeds
    batch = emb.batch_calls[0]
    assert batch == [
        q,
        "copper selectivity",
        "Isolated Cu sites raise ammonia efficiency.",
    ]
    assert batch.count(q) == 1  # q is not embedded twice


def test_broad_lexical_mode_skips_embedding(store: Store) -> None:
    _seed(store, slug="lxA", blocks=_BLOCKS_A, embed=False)
    emb = CountingEmbedder()
    h = _handler(store, emb)
    resp = h.search(
        q="nitrate ammonia",
        queries=["copper"],
        mode="lexical",
        unique_per="chunk",
    )
    assert emb.batch_calls == []
    assert emb.one_calls == []
    assert "block hit" in resp.body


# ── (d) raising embedder degrades broad search to lexical legs ─────


def test_broad_search_degrades_when_embedder_raises(store: Store) -> None:
    _seed(store, slug="dgA", blocks=_BLOCKS_A, embed=False)
    h = _handler(store, BoomEmbedder())
    resp = h.search(
        q="nitrate ammonia",
        queries=["hydrogen evolution"],
        answers=["Copper suppresses the hydrogen evolution reaction."],
        unique_per="chunk",
    )
    # No exception; the lexical legs still answer.
    assert "block hit" in resp.body
    assert "no paper blocks match" not in resp.body
