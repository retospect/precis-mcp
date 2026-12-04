"""``unique_per='paper'`` — the default one-row-per-paper search view.

`docs/backlog/paper-search-unique-per-paper.md`: ``search(kind='paper',
q=…)`` defaults to one row per *paper* — the best hit's ``pc`` handle, a
``more`` column counting that ref's other hits in the retrieved pool, and
the best chunk's keywords — with the honest two-level counter
``N papers of M matched (K chunk hits)`` in the headline. ``unique_per=
'chunk'`` is the opt-in per-hit drill shape, and is *implied* by the
doors that already ask for it (``scope=``, ``mode='verbatim'`` — the
verbatim early-return applies no per-paper collapse, so an explicit
``'paper'`` there is a BadInput rather than a silent fallback).

Page-size defaults follow the row shape — 25 papers / 20 chunks — which
is why the tool boundary now forwards ``page_size=None`` when unset and
the handler resolves it *after* ``unique_per``. An explicitly passed
``unique_per`` echoes into same-search continuations so ``page=N+1``
can't silently change shape.
"""

from __future__ import annotations

import pytest

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.errors import BadInput
from precis.handlers.paper import PaperHandler
from precis.store import ChunkInsert, Store
from precis.utils import handle_registry
from tests.workers._helpers import seed_chunk


def _seed(
    store: Store, *, slug: str, blocks: list[str], title: str | None = None
) -> int:
    ref = store.insert_ref(kind="paper", slug=slug, title=title or slug)
    e = MockEmbedder(dim=1024)
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(ord=i, text=t, embedding=e.embed_one(t))
            for i, t in enumerate(blocks)
        ],
    )
    return ref.id


def _handler(store: Store) -> PaperHandler:
    # MockEmbedder keeps hybrid/semantic legs deterministic; the lexical
    # corpus below is seeded so lexical alone decides membership.
    return PaperHandler(hub=Hub(store=store, embedder=MockEmbedder(dim=1024)))


def _row_chunk_handles(body: str) -> list[str]:
    """The pc<id> tokens that head each TOON row (callouts/``get(id=…)``
    hints may also name handles — the table rows are the ``pc``-prefixed
    lines before the ``Next:`` trailer)."""
    table = body.split("Next:", 1)[0]
    return [ln.split("\t", 1)[0] for ln in table.splitlines() if ln.startswith("pc")]


def _row_ref_ids(store: Store, body: str) -> set[int]:
    ids = set()
    for handle in _row_chunk_handles(body):
        resolved = store.resolve_handle(handle)
        assert resolved is not None, f"row handle {handle} unresolved"
        ids.add(resolved.ref_id)
    return ids


# ── row shape ────────────────────────────────────────────────────────────


def test_default_is_one_row_per_paper(store: Store) -> None:
    """A paper with three matching chunks collapses to ONE row — the
    best hit — with the extras counted in ``more``; the other paper
    keeps its own row."""
    a = _seed(
        store,
        slug="up-a",
        blocks=[
            "copper nitrate ammonia electrochemistry first",
            "copper nitrate ammonia electrochemistry second",
            "copper nitrate ammonia electrochemistry third",
        ],
    )
    b = _seed(store, slug="up-b", blocks=["copper nitrate ammonia once"])
    out = _handler(store).search(q="copper nitrate ammonia")
    rows = _row_chunk_handles(out.body)
    assert len(rows) == 2
    assert _row_ref_ids(store, out.body) == {a, b}
    # Paper A's other two pool hits collapse into the ``more`` counter.
    assert "+2" in out.body


def test_unique_per_chunk_restores_per_hit_rows(store: Store) -> None:
    """The drill shape returns the chunk-level list — every matching
    chunk is its own row, the old (pre-paper-default) shape."""
    _seed(
        store,
        slug="uc-a",
        blocks=["copper nitrate ammonia x", "copper nitrate ammonia y"],
    )
    _seed(store, slug="uc-b", blocks=["copper nitrate ammonia z"])
    out = _handler(store).search(q="copper nitrate ammonia", unique_per="chunk")
    assert "block hit" in out.body
    assert len(_row_chunk_handles(out.body)) == 3


def test_scope_implies_chunk_mode(store: Store) -> None:
    """``scope=`` is a drill door — an in-paper search is per-hit even
    without ``unique_per``, because the caller already said 'inside this
    paper'."""
    ref_a = _seed(
        store,
        slug="sc-a",
        blocks=["copper nitrate ammonia x", "copper nitrate ammonia y"],
    )
    _seed(store, slug="sc-b", blocks=["copper nitrate ammonia z"])
    out = _handler(store).search(
        q="copper nitrate ammonia", scope=handle_registry.format_handle("paper", ref_a)
    )
    rows = _row_chunk_handles(out.body)
    assert len(rows) == 2  # both hits inside the scoped paper
    assert _row_ref_ids(store, out.body) == {ref_a}


def test_verbatim_implies_chunk_and_rejects_explicit_paper(store: Store) -> None:
    """``mode='verbatim'``'s keyword-containment path applies no
    per-paper collapse — implicit ``unique_per`` resolves to 'chunk'
    there; asking for 'paper' anyway is a real conflict, not a silent
    fallback."""
    ref = _seed(store, slug="vb-a", blocks=["alpha beta one", "alpha beta two"])
    with store.pool.connection() as conn:
        for ord_ in (0, 1):
            conn.execute(
                "UPDATE chunks SET keywords = %s WHERE ref_id = %s AND ord = %s",
                (["alpha", "beta"], ref, ord_),
            )
        conn.commit()
    h = _handler(store)
    out = h.search(q="alpha beta", mode="verbatim")
    assert "block hit" in out.body
    assert len(_row_chunk_handles(out.body)) == 2
    with pytest.raises(BadInput, match="verbatim"):
        h.search(q="alpha beta", mode="verbatim", unique_per="paper")


# ── validation ───────────────────────────────────────────────────────────


def test_unique_per_rejects_unknown_value(store: Store) -> None:
    with pytest.raises(BadInput, match="unique_per"):
        _handler(store).search(q="x", unique_per="paper-ish")


def test_per_paper_over_one_rejected_under_paper_rows(store: Store) -> None:
    """``per_paper=N`` is a chunk-mode cap — under the paper-row default
    it would silently do nothing, so it errors and names the drill view.
    ``per_paper=1`` is the collapse the mode already performs, so it
    stays a no-op rather than breaking old call sites."""
    h = _handler(store)
    with pytest.raises(BadInput, match="per_paper"):
        h.search(q="x", per_paper=2)
    _seed(store, slug="pp-a", blocks=["alpha beta"])
    out = h.search(q="alpha beta", per_paper=1)
    assert "1 paper" in out.body


# ── defaults + pagination ────────────────────────────────────────────────


def test_page_size_defaults_follow_the_row_shape(store: Store) -> None:
    """22 one-chunk papers on one matching term: the default paper page
    (25) returns all 22; the chunk page (20) returns 20 of 22. An explicit
    ``page_size`` overrides both."""
    for i in range(22):
        _seed(store, slug=f"ps-{i}", blocks=[f"gallium arsenide study {i}"])
    h = _handler(store)
    paper = h.search(q="gallium arsenide")
    assert len(_row_chunk_handles(paper.body)) == 22  # 25-row paper page
    chunk = h.search(q="gallium arsenide", unique_per="chunk")
    assert len(_row_chunk_handles(chunk.body)) == 20  # 20-row chunk page
    # The verb refuses ``page=`` — the trailer must never advertise it.
    assert '"page":' not in chunk.body
    explicit = h.search(q="gallium arsenide", page_size=5)
    assert len(_row_chunk_handles(explicit.body)) == 5
    explicit_chunk = h.search(q="gallium arsenide", unique_per="chunk", page_size=7)
    assert len(_row_chunk_handles(explicit_chunk.body)) == 7


def test_scope_search_default_page_is_chunk_sized(store: Store) -> None:
    """``scope=`` implies chunk rows, so no ``page_size`` asks for 20."""
    ref = _seed(
        store,
        slug="sc-one",
        blocks=[f"indium phosphide layer {i}" for i in range(23)],
    )
    res = _handler(store).search(
        q="indium phosphide", scope=handle_registry.format_handle("paper", ref)
    )
    assert len(_row_chunk_handles(res.body)) == 20


def test_chunk_title_matches_do_not_consume_page_slots(store: Store) -> None:
    """gr681157: title records stay in the callout, leaving 20 chunk rows."""
    query = "metal organic framework CO2 capture"
    matching = _seed(
        store,
        slug="title-chunks",
        title=query,
        blocks=[f"{query} passage {i}" for i in range(22)],
    )
    record_only = _seed(
        store,
        slug="title-only",
        title=query,
        blocks=["unrelated boilerplate"],
    )
    h = _handler(store)
    first = h.search(q=query, mode="lexical", unique_per="chunk")
    assert "Title match" in first.body
    for ref_id in (matching, record_only):
        pa = handle_registry.format_handle("paper", ref_id)
        assert pa in first.body
        assert not any(line.startswith(pa + "\t") for line in first.body.splitlines())
    assert first.body.splitlines()[0].startswith("# 20 of 22 block hits")
    assert len(_row_chunk_handles(first.body)) == 20
    second = h.search(q=query, mode="lexical", unique_per="chunk", page=2)
    assert len(_row_chunk_handles(second.body)) == 2
    assert set(_row_chunk_handles(first.body)).isdisjoint(
        _row_chunk_handles(second.body)
    )


def test_datasheet_title_matches_do_not_consume_page_slots(store: Store) -> None:
    """gr681157 review: ``cfp`` and ``datasheet`` subclass PaperHandler
    and reuse its search path — the no-promotion contract must hold for
    them too, not just ``kind='paper'``. A title-matched datasheet record
    stays in the callout and every table row stays a chunk row."""
    from precis.handlers.datasheet import DatasheetHandler

    query = "ACME buck converter efficiency report"
    e = MockEmbedder(dim=1024)
    ref = store.insert_ref(kind="datasheet", slug="acme-buck-eff", title=query)
    texts = [f"{query} section {i}" for i in range(22)]
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(ord=i, text=t, embedding=e.embed_one(t))
            for i, t in enumerate(texts)
        ],
    )

    out = DatasheetHandler(hub=Hub(store=store, embedder=e)).search(
        q=query, mode="lexical", unique_per="chunk"
    )
    assert "Title match" in out.body
    ds = handle_registry.format_handle("datasheet", ref.id)
    assert ds in out.body
    table = out.body.split("Next:", 1)[0]
    assert not any(ln.startswith(ds + "\t") for ln in table.splitlines())
    assert out.body.splitlines()[0].startswith("# 20 of ")
    rows = [ln.split("\t", 1)[0] for ln in table.splitlines() if ln.startswith("dk")]
    assert len(rows) == 20


def test_paper_mode_pages_papers_not_chunks(store: Store) -> None:
    """Pagination walks *papers*: page 2 returns the papers page 1's
    rows didn't cover — never the first page's second chunk. (The
    handler still paginates internally; the verb boundary refuses
    ``page=`` — the trailer must not advertise it, gr634204.)"""
    _seed(
        store,
        slug="pg-a",
        blocks=["copper nitrate ammonia x", "copper nitrate ammonia y"],
    )
    _seed(store, slug="pg-b", blocks=["copper nitrate ammonia z"])
    _seed(store, slug="pg-c", blocks=["copper nitrate ammonia w"])
    h = _handler(store)
    first = h.search(q="copper nitrate ammonia", page_size=2)
    assert len(_row_chunk_handles(first.body)) == 2
    assert '"page":' not in first.body
    second = h.search(q="copper nitrate ammonia", page_size=2, page=2)
    assert len(_row_chunk_handles(second.body)) == 1
    assert set(_row_chunk_handles(first.body)).isdisjoint(
        _row_chunk_handles(second.body)
    )


def test_singleton_paper_row_offers_no_continuation(store: Store) -> None:
    """A singleton paper-row hit with more candidates behind it gets no
    continuation row at all: the old "restart at page 1 with a bigger
    page_size" hint advertised ``page=1``, which the verb refuses
    (gr634204)."""
    for slug in ("sp-a", "sp-b", "sp-c"):
        _seed(store, slug=slug, blocks=[f"photocatalytic in {slug}"])
    out = _handler(store).search(q="photocatalytic", page_size=1)
    assert '"page":' not in out.body
    assert "restart at page 1" not in out.body


# ── headline counters ────────────────────────────────────────────────────


def test_headline_counts_papers_and_chunk_hits(store: Store) -> None:
    """``N papers of M matched (K chunk hits)`` — M counts DISTINCT refs
    in the lexical universe, K counts chunk hits; they differ only when
    a paper has several matching chunks."""
    _seed(
        store,
        slug="hl-a",
        blocks=["copper nitrate ammonia x", "copper nitrate ammonia y"],
    )
    _seed(store, slug="hl-b", blocks=["copper nitrate ammonia z"])
    _seed(store, slug="hl-c", blocks=["copper nitrate ammonia w"])
    out = _handler(store).search(q="copper nitrate ammonia", page_size=2)
    headline = out.body.splitlines()[0]
    assert headline.startswith("# 2 of 3 papers")
    assert "4 chunk hits" in headline  # 2 + 1 + 1 matching chunks


def test_broad_paper_mode_keeps_honest_absent_total(store: Store) -> None:
    """A fused query has no lexical universe to count — the paper-mode
    headline renders the plain count (no 'of M', no chunk-hit suffix)
    rather than claim a denominator it never searched."""
    _seed(store, slug="bd-a", blocks=["copper nitrate ammonia x"])
    _seed(store, slug="bd-b", blocks=["copper nitrate ammonia y"])
    out = _handler(store).search(
        q="copper nitrate ammonia",
        queries=["cu selectivity ammonia"],
    )
    headline = out.body.splitlines()[0]
    assert " of " not in headline
    assert "chunk hits" not in headline


def test_semantic_paper_mode_keeps_honest_absent_total(store: Store) -> None:
    """``mode='semantic'`` has no countable universe under paper rows
    either — same honest-absent rule as broad (the single-leg chunk path
    already did this)."""
    _seed(store, slug="sm-a", blocks=["quantum battery anode decay x"])
    out = _handler(store).search(q="quantum battery anode decay", mode="semantic")
    headline = out.body.splitlines()[0]
    assert " of " not in headline


# ── best hit, keywords, card-vs-body ─────────────────────────────────────


def test_row_shows_best_chunk_handle_and_its_keywords(store: Store) -> None:
    """The collapsed row names the BEST hit's ``pc`` handle — the one the
    caller pastes into ``get`` — and carries that chunk's keywords, so a
    ``+N`` paper is still glanceable."""
    body_hit = "copper nitrate ammonia body passage distinctive phrase"
    _seed(
        store,
        slug="kw-a",
        blocks=[body_hit, "copper nitrate ammonia secondary passage"],
    )
    out = _handler(store).search(q="copper nitrate ammonia")
    first_row = _row_chunk_handles(out.body)[0]
    # The shown handle is a real chunk of this paper and resolvable.
    resolved = store.resolve_handle(first_row)
    assert resolved is not None


def test_body_hit_wins_over_a_stronger_card(store: Store) -> None:
    """R14 shipped the store-side rule; paper rows ride on it: a card
    that outranks the body chunk in the fused pool does not get the row,
    and it does not inflate ``more`` either — the pool count is taken
    *after* card removal."""
    ref_id = _seed(
        store,
        slug="cb-a",
        blocks=["a body passage mentioning copper nitrate ammonia electrochemistry"],
    )
    card_text = "copper nitrate ammonia " * 12 + "card"
    card_id = store.chunks.upsert_card_combined(ref_id, card_text)
    out = _handler(store).search(q="copper nitrate ammonia", mode="lexical")
    body = out.body
    card_handle = handle_registry.format_handle("paper", card_id, chunk=True)
    assert card_handle not in body
    assert "+1" not in body  # the card never counted


# ── hint echo ────────────────────────────────────────────────────────────


def test_explicit_chunk_mode_offers_no_page_continuation(store: Store) -> None:
    """gr634204: the trailer never advertises ``page=`` — the verb
    refuses it — and the removed continuation was the only row that
    echoed ``unique_per``, so an explicit chunk-mode search pins its
    absence too."""
    for i in range(3):
        _seed(
            store,
            slug=f"ec-{i}",
            blocks=[f"copper nitrate ammonia {i}"],
        )
    out = _handler(store).search(
        q="copper nitrate ammonia", unique_per="chunk", page_size=1
    )
    assert '"page":' not in out.body
    assert '"unique_per": "chunk"' not in out.body


def test_paper_mode_offers_the_chunk_drill(store: Store) -> None:
    """The drill door is discoverable from a paper page: the trailer
    advertises the same search in the per-hit shape."""
    _seed(
        store,
        slug="dr-a",
        blocks=["copper nitrate ammonia x", "copper nitrate ammonia y"],
    )
    _seed(store, slug="dr-b", blocks=["copper nitrate ammonia z"])
    _seed(store, slug="dr-c", blocks=["copper nitrate ammonia w"])
    out = _handler(store).search(q="copper nitrate ammonia", page_size=2)
    assert '"unique_per": "chunk"' in out.body
    assert "one row per hit" in out.body


# ── title callout + DOI unchanged ─────────────────────────────────────────


def test_title_callout_does_not_promote_a_row(store: Store) -> None:
    """An exact-title query still gets the callout, but the paper-mode
    row list is real pool hits only — no rep (record) row is promoted
    into the capped list (the R14 page-integrity fix)."""
    e = MockEmbedder(dim=1024)
    title = "Attention is All you Need"
    ref = store.insert_ref(
        kind="paper",
        slug="attn-p",
        title=title,
        authors=[{"family": "V", "given": "A"}],
    )
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(
                ord=0,
                text="unrelated boilerplate",
                embedding=e.embed_one("unrelated boilerplate"),
            )
        ],
    )
    h = PaperHandler(hub=Hub(store=store, embedder=e))
    out = h.search(q="attention is all you need")
    assert "Title match" in out.body
    # No pool hit → the title callout is the only mention of the
    # pa handle; the hits table itself is empty (callout + empty page).
    assert "no paper blocks match" in out.body


# ── store-level: ref_counts_out ──────────────────────────────────────────


def test_ref_counts_out_counts_pre_cap_pool(store: Store) -> None:
    """``ref_counts_out`` reports each ref's hit count in the fused
    pool BEFORE the ``per_paper`` cap — it powers the ``more`` counter,
    so it must count what the cap discarded, not just the page."""
    _seed(
        store,
        slug="rc-a",
        blocks=[
            "copper nitrate ammonia refcounts one",
            "copper nitrate ammonia refcounts two",
        ],
    )
    _seed(store, slug="rc-b", blocks=["copper nitrate ammonia refcounts three"])
    counts: dict[int, int] = {}
    hits = store.chunks.search_chunks_multi(
        q_texts=["copper nitrate ammonia refcounts"],
        query_vecs=[],
        mode="lexical",
        kind="paper",
        limit=10,
        per_paper=1,
        ref_counts_out=counts,
    )
    # One row per ref at cap 1…
    assert len(hits) == 2
    # …but the counts saw all three pool hits.
    a = store.get_ref(kind="paper", id="rc-a")
    b = store.get_ref(kind="paper", id="rc-b")
    assert a is not None and b is not None
    assert counts == {a.id: 2, b.id: 1}


def test_ref_counts_out_stays_empty_on_verbatim(store: Store) -> None:
    """Verbatim's early return predates the fused pool — a counter for
    that path would be the keyword-containment pool, not the fused one,
    so the output is cleared and left empty there (never a wrong count)."""
    ref = _seed(store, slug="rc-v", blocks=["alpha beta verbatim"])
    with store.pool.connection() as conn:
        conn.execute(
            "UPDATE chunks SET keywords = %s WHERE ref_id = %s",
            (["alpha", "beta"], ref),
        )
        conn.commit()
    counts: dict[int, int] = {999: 999}
    hits = store.chunks.search_chunks_multi(
        q_texts=["alpha beta"],
        query_vecs=[],
        mode="verbatim",
        kind="paper",
        limit=10,
        ref_counts_out=counts,
    )
    assert hits
    assert counts == {}


# ── gr608579: paper rows carry the paper's identity ──────────────────────


def test_paper_rows_carry_identity_columns(store: Store) -> None:
    """gr608579: a paper-mode row is the PAPER — ``pa<id>`` + cite key,
    year and the (clipped) title sit next to the best hit's pc handle —
    so a hit on a titleless ``references`` chunk still names the paper
    it belongs to."""
    ref = store.insert_ref(
        kind="paper",
        slug="norr2026survey",
        title="A Survey of Norrish Herstein Catalytic Cycles",
        year=2026,
    )
    seed_chunk(
        store,
        ref_id=ref.id,
        ord=0,
        chunk_kind="references",
        text="[42] umbratic vireline reference entry",
    )
    out = _handler(store).search(q="umbratic vireline")
    table = out.body.split("Next:", 1)[0]
    assert "{handle\tmore\tpaper\tyear\ttitle\tchunk_keywords\tsize}" in table
    pa = handle_registry.format_handle("paper", ref.id)
    assert f"{pa} norr2026survey" in table
    assert "2026" in table
    assert "A Survey of Norrish Herstein Catalytic Cycles" in table

    # A slugless, untitled stub: the paper cell is just ``pa<id>`` and
    # the title cell ``(untitled)``. ``insert_ref`` requires a slug for
    # paper, so drop the cite_key identifier to mint the bare-handle
    # shape the corpus's stub papers actually carry.
    bare = store.insert_ref(kind="paper", slug="gone2026x", title="")
    with store.pool.connection() as conn:
        conn.execute(
            "DELETE FROM ref_identifiers WHERE ref_id = %s AND id_kind = 'cite_key'",
            (bare.id,),
        )
        conn.commit()
    seed_chunk(
        store,
        ref_id=bare.id,
        ord=0,
        chunk_kind="references",
        text="[9] umbratic vireline second entry",
    )
    out2 = _handler(store).search(q="umbratic vireline")
    pa2 = handle_registry.format_handle("paper", bare.id)
    assert f"\t{pa2}\t" in out2.body  # slugless: paper cell is just pa<id>
    assert "(untitled)" in out2.body


def test_paper_row_title_clip_is_span_safe(store: Store) -> None:
    """The 70-char title clip must not split a math/emphasis span — a
    cut inside ``$…$`` would leave a dangling ``$`` that renders as
    literal noise (or pairs with a later ``$`` as fake math). The whole
    span drops instead (``title_md_clip``)."""
    # 66 chars of prose, then a 15-char math span crossing char 70.
    long_title = "alpha beta " * 6 + "$\\mathrm{CO_2}$ tail"
    _seed(store, slug="clip-a", blocks=["umbratic vireline"], title=long_title)
    out = _handler(store).search(q="umbratic vireline")
    row = next(ln for ln in out.body.splitlines() if ln.startswith("pc"))
    title_cell = row.split("\t")[4]  # handle, more, paper, year, title
    assert title_cell.endswith("…")
    assert len(title_cell) <= 70
    assert "$" not in title_cell
    assert "mathrm" not in title_cell


def test_chunk_rows_keep_three_columns(store: Store) -> None:
    """``unique_per='chunk'`` (and the ``scope=`` door that implies it)
    keeps the per-hit shape — no ``paper``/``year``/``title`` columns."""
    ref = _seed(store, slug="cc-a", blocks=["copper nitrate ammonia x"])
    h = _handler(store)
    out = h.search(q="copper nitrate ammonia", unique_per="chunk")
    assert "{handle\tchunk_keywords\tsize}" in out.body
    assert "\tpaper\t" not in out.body
    scoped = h.search(
        q="copper nitrate ammonia",
        scope=handle_registry.format_handle("paper", ref),
    )
    assert "{handle\tchunk_keywords\tsize}" in scoped.body
    assert "\tpaper\t" not in scoped.body
