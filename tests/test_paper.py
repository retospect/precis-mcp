"""PaperHandler tests: get() with views, chunk selectors, search."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from precis.dispatch import Hub
from precis.embedder import MockEmbedder
from precis.errors import BadInput, NotFound, Unsupported
from precis.handlers.draft import DraftHandler
from precis.handlers.paper import PaperHandler, _maybe_resolve_doi, _parse_paper_id
from precis.handlers.todo import TodoHandler
from precis.mcpd.calls import extract
from precis.mcpd.verbcall import render_verb
from precis.mcpd.wire import Refusal, to_legacy
from precis.runtime import PrecisRuntime
from precis.store import ChunkInsert, Store
from precis.store.types import Tag
from precis.utils import handle_registry
from precis.utils.eye_render import _CHUNK_SUMMARY_CAP, _HOME_BACK, _HOME_FWD
from tests.conftest import chunk_handle, record_handle
from tests.hintcheck import assert_hints_round_trip, extract_hints, parse_hint

# ---------------------------------------------------------------------------
# Slug parsing — pure logic, no DB
# ---------------------------------------------------------------------------


class TestParsePaperId:
    def test_plain_slug(self) -> None:
        assert _parse_paper_id("wang2020state") == ("wang2020state", None, None, None)

    def test_chunk_single(self) -> None:
        slug, rng, view, _sw = _parse_paper_id("wang2020state~38")
        assert slug == "wang2020state"
        assert rng == (38, 38)
        assert view is None

    def test_chunk_range(self) -> None:
        slug, rng, view, _sw = _parse_paper_id("wang2020state~38..42")
        assert slug == "wang2020state"
        assert rng == (38, 42)
        assert view is None

    def test_view_path_cite_bib(self) -> None:
        slug, rng, view, _sw = _parse_paper_id("wang2020state/cite/bib")
        assert slug == "wang2020state"
        assert rng is None
        assert view == "bibtex"

    def test_view_path_abstract(self) -> None:
        _, _, view, _ = _parse_paper_id("wang2020state/abstract")
        assert view == "abstract"

    def test_view_path_toc(self) -> None:
        _, _, view, _ = _parse_paper_id("wang2020state/toc")
        assert view == "toc"

    def test_range_with_view_combo(self) -> None:
        """Phase 3.5: ``slug~A..B/toc`` is the drill-down form."""
        slug, rng, view, _sw = _parse_paper_id("wang2020state~46..105/toc")
        assert slug == "wang2020state"
        assert rng == (46, 105)
        assert view == "toc"

    def test_single_chunk_with_view_combo(self) -> None:
        """``slug~38/toc`` is also legal (TOC scoped to a single block)."""
        slug, rng, view, _sw = _parse_paper_id("wang2020state~38/toc")
        assert rng == (38, 38)
        assert view == "toc"

    def test_invalid_chunk_selector(self) -> None:
        with pytest.raises(BadInput):
            _parse_paper_id("wang2020state~xyz")

    def test_chunk_handle_selector_names_direct_get(self) -> None:
        """gr572709: a ``~pc<N>`` selector — the render headlines blocks
        by chunk handle, so ``pa<N>~pc<M>`` is a natural misassembly —
        refuses naming the call that works (the handle is a complete id)."""
        with pytest.raises(BadInput) as exc:
            _parse_paper_id("pa483138~pc4770053")
        nxt = exc.value.next
        assert (
            isinstance(nxt, str)
            and 'get {"path": "paper/get", "id": "pc4770053"}' in nxt
        )

    def test_negative_chunk_single(self) -> None:
        """gr334152: a card-variant chunk's ord (``-1``) must parse — a
        search-emitted ``pc<id>`` handle for one round-trips through
        ``slug~-1`` (see ``dispatch._maybe_infer_kind_from_handle``)."""
        slug, rng, view, _sw = _parse_paper_id("wang2020state~-1")
        assert slug == "wang2020state"
        assert rng == (-1, -1)
        assert view is None

    def test_inverted_range_rejected(self) -> None:
        with pytest.raises(BadInput, match="empty chunk range"):
            _parse_paper_id("wang2020state~5..3")

    def test_sentences_window_combo(self) -> None:
        """gr716229: ``slug~38/sentences/s40..80`` is the resumable
        numbered read — window parsed separately, chunk-local indices."""
        slug, rng, view, sw = _parse_paper_id("wang2020state~38/sentences/s40..80")
        assert slug == "wang2020state"
        assert rng == (38, 38)
        assert view == "sentences"
        assert sw == (40, 80)
        _, _, _, open_sw = _parse_paper_id("wang2020state~38/sentences/s40..")
        assert open_sw == (40, None)

    def test_sentences_window_rejected_on_other_views(self) -> None:
        with pytest.raises(BadInput):
            _parse_paper_id("wang2020state~38/toc/s40..80")
        with pytest.raises(BadInput):
            _parse_paper_id("wang2020state~38/sentences/s80..40")

    def test_unknown_view_path(self) -> None:
        with pytest.raises(BadInput):
            _parse_paper_id("wang2020state/notarealview")

    def test_invalid_slug(self) -> None:
        with pytest.raises(BadInput):
            _parse_paper_id("/cite/bib")

    def test_list_view_error_echoes_requested_kind(self) -> None:
        """gr48511: `get(kind='cfp', id='/recent')` used to reply "paper has
        no list view" — leaking the internal handler kind. The message and
        the next-hint must echo the caller-requested kind instead."""
        with pytest.raises(BadInput) as exc:
            _parse_paper_id("/recent", "cfp")
        assert "cfp has no list view" in str(exc.value)
        assert (
            exc.value.next is not None and 'get {"path": "cfp/get"}' in exc.value.next
        )
        # The default (paper) path is unchanged.
        with pytest.raises(BadInput) as exc2:
            _parse_paper_id("/recent")
        assert "paper has no list view" in str(exc2.value)


# ---------------------------------------------------------------------------
# DOI-form id resolution
# ---------------------------------------------------------------------------


class TestResolveDoi:
    """``_maybe_resolve_doi`` routes DOI-form ids through meta->>'doi'."""

    def test_lookup_never_queues_or_marks(
        self, store: Store, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr715563: holdings checks must not acquire or schedule work."""
        from unittest.mock import Mock

        queued = Mock(side_effect=AssertionError("lookup queued ingest"))
        active = Mock(side_effect=AssertionError("lookup marked active"))
        cite = Mock(side_effect=AssertionError("lookup marked cite resolve"))
        monkeypatch.setattr("precis.handlers.paper._queue_doi_ingest", queued)
        monkeypatch.setattr("precis.workers.inbound_chase.mark_paper_active", active)
        monkeypatch.setattr(
            "precis.workers.cite_resolve.mark_paper_for_cite_resolve", cite
        )
        ref_id = _seed_paper(store, doi="10.1111/jnc.13915")
        handler = PaperHandler(hub=Hub(store=store))
        for address in ("10.1111/jnc.13915", "wang2020state", f"pa{ref_id}"):
            result = handler.get(id=address, view="lookup")
            assert f"held — pa{ref_id}" in result.body
        assert f"held — pa{ref_id}" in handler.get(id="wang2020state/lookup").body
        with pytest.raises(BadInput):
            handler.get(view="lookup")
        with pytest.raises(BadInput):
            handler.get(id="10.1111/jnc.13915", view="lookup", q="text")
        missing = [f"10.9999/missing{i}" for i in range(6)]
        for address in missing:
            result = handler.get(id=address, view="lookup")
            assert "not held" in result.body
            assert result.result_count == 0
        result = handler.get(id=["10.1111/jnc.13915", *missing], view="lookup")
        assert result.result_count == 1
        assert result.body.count("not held") == 6
        queued.assert_not_called()
        active.assert_not_called()
        cite.assert_not_called()

    def test_non_doi_passthrough(self, store: Store) -> None:
        # Slug-form inputs are untouched — no DB lookup, no error.
        assert _maybe_resolve_doi(store, "wang2020state") == "wang2020state"
        assert _maybe_resolve_doi(store, "wang2020state~38") == "wang2020state~38"
        assert _maybe_resolve_doi(store, "wang2020state/abstract") == (
            "wang2020state/abstract"
        )

    def test_doi_translates_to_slug(self, store: Store) -> None:
        _seed_paper(store, slug="wang2020state", doi="10.1111/jnc.13915")
        assert _maybe_resolve_doi(store, "10.1111/jnc.13915") == "wang2020state"

    def test_doi_preserves_chunk_selector(self, store: Store) -> None:
        _seed_paper(store, slug="wang2020state", doi="10.1038/s41598-023-44772-6")
        assert (
            _maybe_resolve_doi(store, "10.1038/s41598-023-44772-6~38..42")
            == "wang2020state~38..42"
        )

    def test_doi_with_dots_in_suffix(self, store: Store) -> None:
        # Suffixes like ``jnc.13915`` carry dots; the slug parser would
        # reject these at the ``.`` — DOI resolution short-circuits that.
        _seed_paper(store, slug="smith2019foo", doi="10.1016/j.ejphar.2025.177633")
        assert (
            _maybe_resolve_doi(store, "10.1016/j.ejphar.2025.177633") == "smith2019foo"
        )

    def test_unknown_doi_raises_notfound(self, store: Store) -> None:
        _seed_paper(store, doi="10.1/x")
        with pytest.raises(NotFound, match="DOI .* not ingested"):
            _maybe_resolve_doi(store, "10.9999/nope")

    def test_doi_wrappers_and_case_resolve(self, store: Store) -> None:
        """gr484234: every DOI spelling resolves — doi:/DOI: prefixes,
        doi.org URLs, mixed case — not only the bare ``10.`` form."""
        _seed_paper(store, slug="wang2020state", doi="10.1111/jnc.13915")
        for raw in (
            "doi:10.1111/jnc.13915",
            "DOI:10.1111/JNC.13915",
            "https://doi.org/10.1111/jnc.13915",
            "http://dx.doi.org/10.1111/JNC.13915",
            "doi.org/10.1111/jnc.13915",
            "10.1111/JNC.13915",
        ):
            assert _maybe_resolve_doi(store, raw) == "wang2020state", raw

    def test_arxiv_form_resolves(self, store: Store) -> None:
        rid = _seed_paper(store, slug="smith2019foo", doi=None)
        store.insert_ref_identifiers(rid, [("arxiv", "2401.00001", "manual")])
        for raw in ("2401.00001", "arxiv:2401.00001v2", "2401.00001~3"):
            got = _maybe_resolve_doi(store, raw)
            assert got.startswith("smith2019foo"), raw

    def test_unknown_arxiv_raises_notfound_with_mint_hint(self, store: Store) -> None:
        with pytest.raises(NotFound) as exc_info:
            _maybe_resolve_doi(store, "2401.99999")
        hint = exc_info.value.next
        assert isinstance(hint, list)
        assert hint[0] == 'create {"path": "paper/put", "arxiv": "2401.99999"}'

    def test_uningested_arxiv_get_names_the_ingest_call(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr518634: ``get(kind='paper', id='1412.6980', view='bibtex')``
        on an un-ingested arXiv id retried 9x on a bare NotFound. The
        refusal must lead to the working call — the ingest/stub mint for
        that exact id — whatever view the caller asked for."""
        for view in (None, "bibtex", "abstract"):
            with pytest.raises(NotFound) as exc_info:
                handler.get(id="1412.6980", view=view)
            hint = exc_info.value.next
            assert isinstance(hint, list)
            assert hint[0] == 'create {"path": "paper/put", "arxiv": "1412.6980"}', view

    def test_bare_digits_passthrough_to_slug_path(self, store: Store) -> None:
        """Digits look PubMed-shaped but are also the slug resolver's
        ref_id fallback — a miss must not intercept them."""
        assert _maybe_resolve_doi(store, "9999999") == "9999999"

    def test_unknown_doi_hint_routes_to_working_recovery(self, store: Store) -> None:
        """The NotFound-DOI hint must not suggest the broken
        ``cited_in='doi:...'`` recipe (gr311341) — the link parser
        rejects a bare ``doi:`` outright ("unknown kind 'doi' in link
        target", see ``_link_target._kind_is_numeric``), so following
        the old hint always failed. It should point at the two paths
        that actually work: minting the paper stub directly, or a
        finding in acquisition mode (``wants=``/``provenance=``, per
        precis-finding-help)."""
        _seed_paper(store, doi="10.1/x")
        with pytest.raises(NotFound) as exc_info:
            _maybe_resolve_doi(store, "10.9999/nope")
        hint = exc_info.value.next
        assert hint is not None
        hint_text = hint if isinstance(hint, str) else " ".join(hint)
        assert "cited_in='doi:" not in hint_text
        assert 'create {"path": "paper/put", "doi": "10.9999/nope"}' in hint_text
        assert '"wants": [{"doi": "10.9999/nope"}]' in hint_text
        assert '"provenance":' in hint_text
        # Every advertised call must parse — a malformed call here leaves
        # the recovery hint unrunnable.
        assert isinstance(hint, list)
        for line in hint:
            verb, _kwargs = parse_hint(line)
            assert verb in ("put", "search")
        verb, kwargs = parse_hint('create {"path": "paper/put", "doi": "10.9999/nope"}')
        assert verb == "put"
        assert kwargs == {"kind": "paper", "doi": "10.9999/nope"}

    def test_unknown_doi_hint_leads_with_mint(self, store: Store) -> None:
        """gr739681: the resolver's hint opens with the exact mint
        call. The resolver is shared (``scope=``/``exclude=`` lookups,
        edit doors) — the get path queues the bounded ingest itself
        (:func:`_queue_doi_ingest`, gr819220), so this hint is the
        non-get doors' offer. Nothing is written by the refused
        lookup."""
        before = len(store.list_refs(kind="paper", limit=50))
        with pytest.raises(NotFound) as exc_info:
            _maybe_resolve_doi(store, "10.9999/nope")
        hint = exc_info.value.next
        assert isinstance(hint, list)
        assert hint[0] == 'create {"path": "paper/put", "doi": "10.9999/nope"}'
        assert "queue" not in "\n".join(hint)
        assert len(store.list_refs(kind="paper", limit=50)) == before

    def test_unknown_doi_hint_stays_bounded(self, store: Store) -> None:
        """gr516710: the MCP client already appends the tool schema on
        isError, so the identifier-miss hint must stay a hint — mint,
        finding-put, search — not a wall."""
        with pytest.raises(NotFound) as exc_info:
            _maybe_resolve_doi(store, "10.9999/nope")
        hint = exc_info.value.next
        assert isinstance(hint, list)
        assert len("\n".join(hint)) <= 500

    def test_get_by_doi_end_to_end(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, slug="wang2020state", doi="10.1111/jnc.13915")
        resp = handler.get(id="10.1111/jnc.13915")
        assert record_handle(store, "wang2020state") in resp.body
        assert "State of the art" in resp.body

    def test_get_by_doi_with_view_kwarg(
        self, store: Store, handler: PaperHandler
    ) -> None:
        # DOI + ``view=`` kwarg is the supported combo (path-view
        # forms like ``/abstract`` don't work on DOIs).
        _seed_paper(
            store,
            slug="wang2020state",
            doi="10.1111/jnc.13915",
            abstract="A long-form abstract here.",
        )
        resp = handler.get(id="10.1111/jnc.13915", view="abstract")
        assert "A long-form abstract here." in resp.body


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _seed_paper(
    store: Store,
    *,
    slug: str = "wang2020state",
    title: str = "State of the art in nitrate reduction",
    authors: list[dict[str, Any]] | None = None,
    year: int | None = 2020,
    journal: str = "Nature",
    doi: str | None = "10.1/x",
    abstract: str = "An abstract.",
    blocks: list[str] | None = None,
    embedder: MockEmbedder | None = None,
) -> int:
    e = embedder or MockEmbedder(dim=1024)
    # v2: authors + year are first-class columns; journal/doi/abstract
    # stay in meta. The bibtex / RIS / EndNote renderers read
    # ``Ref.authors`` / ``Ref.year`` directly.
    author_dicts = authors or [{"name": "Wang, Q."}]
    ref = store.insert_ref(
        kind="paper",
        slug=slug,
        title=title,
        provider="manual",
        authors=author_dicts,
        year=year,
        meta={
            "authors": author_dicts,  # legacy duplicate; some readers still consult meta
            "year": year,  # legacy duplicate
            "journal": journal,
            "doi": doi,
            "abstract": abstract,
        },
    )
    # Mirror the ingest path: every paper ref also lands an alias
    # row so DOI-form ``get(id=...)`` lookups resolve via
    # `ref_identifiers` rather than scanning `refs.meta`.
    if doi:
        store.insert_ref_identifiers(ref.id, [("doi", doi, "manual")])
    if blocks is None:
        blocks = ["Introduction.", "Methods.", "Results.", "Discussion."]
    store.chunks.insert_chunks(
        ref.id,
        [
            ChunkInsert(ord=i, text=t, embedding=e.embed_one(t))
            for i, t in enumerate(blocks)
        ],
    )
    return ref.id


def _seed_pa575811_like(store: Store) -> int:
    """pa575811's shape on prod — gr621056's dogfood paper: 162 body
    chunks, ~90 kB total (~566 B/chunk), keywords on ~3/4 of chunks, in
    regimes weak enough that the clusterer folds most of the body into
    one giant cluster (prod's TOC showed a single ``~21..156 / 74 kB``
    row). Returns ref_id."""
    ref = store.insert_ref(
        kind="paper",
        slug="moglich-bph",
        title="Comparative analysis of two paradigm bacteriophytochromes",
        provider="manual",
    )
    topics = [
        "bacteriophytochrome phytochrome photoreceptor",
        "DrBphP RpBphP chromophore biliverdin",
        "red light absorption spectra dark state",
        "photoconversion Pr Pfr photostationary",
        "structure crystal dimer PAS GAF PHY",
        "histidine kinase two-component signalling",
        "enzymatic activity turnover assay",
        "discussion comparison paradigm opposite",
    ]
    para = (
        "Purified protein samples were illuminated at the indicated "
        "wavelength and absorption spectra were recorded between 250 and "
        "900 nm; reported values are means over three independent "
        "preparations with standard deviations. The dark-reversion "
        "kinetics were fitted to a biexponential model and the "
        "chromophore environment was assessed by site-directed "
        "mutagenesis of conserved residues in the GAF domain pocket. "
    )
    texts = []
    for i in range(162):
        body = f"Section paragraph {i} on {topics[(i // 20) % len(topics)]}. " + para
        if i == 75:
            body += (
                "GOLD: DrBphP and RpBphP1 adopt opposite signalling states in "
                "the dark — DrBphP relaxes to Pfr, RpBphP1 to Pr."
            )
        texts.append(body)
    store.chunks.insert_chunks(
        ref.id, [ChunkInsert(ord=i, text=t) for i, t in enumerate(texts)]
    )
    with store.pool.connection() as conn:
        for i in range(162):
            if i % 4 == 3:  # ~1/4 keyword-barren, like prod's 120/162 coverage
                continue
            conn.execute(
                "UPDATE chunks SET keywords = %s WHERE ref_id = %s AND ord = %s",
                (topics[(i // 20) % len(topics)].split(), ref.id, i),
            )
    return ref.id


@pytest.fixture
def handler(hub: Hub) -> PaperHandler:
    return PaperHandler(hub=hub)


def test_cited_chunk_returns_universal_handle(store: Store) -> None:
    """``_cited_chunk`` (the reader's ``?chunk=`` / Jump / TOC resolver) returns
    the chunk's ``pc<chunk_id>`` universal handle alongside ord/text/page, so
    the Jump card can show the durable pointer, not just "chunk N".

    Real-PG regression: the raw SQL selects ``chunk_id`` (the PK column is
    ``chunk_id``, not ``id``) — the FakeStore route tests never execute this
    SQL, so a wrong column name would pass CI there and 500 in production.
    """
    from precis_web.routes.papers import _cited_chunk

    ref_id = _seed_paper(
        store,
        slug="carbonx",
        blocks=["Introduction.", "Table 1 summarizes properties.", "Methods."],
    )
    cited = _cited_chunk(store, ref_id, "1")
    assert cited is not None
    assert cited["ord"] == 1
    assert cited["text"].startswith("Table 1")
    assert cited["handle"] == chunk_handle(store, "carbonx", ord=1)
    assert cited["handle"].startswith("pc")
    # The compound handle the TOC displays resolves for THIS paper …
    assert _cited_chunk(store, ref_id, f"pa{ref_id}~1") is not None
    # … but a compound handle naming a different paper never resolves here.
    assert _cited_chunk(store, ref_id, "pa999999~1") is None


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


class TestOverview:
    def test_basic_overview(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store)
        resp = handler.get(id="wang2020state")
        body = resp.body
        # the paper is addressed by its record handle (pa<id>).
        assert record_handle(store, "wang2020state") in body
        assert "State of the art in nitrate reduction" in body
        assert "Wang, Q." in body
        assert "Nature" in body
        assert "2020" in body
        assert "10.1/x" in body
        assert "4 blocks" in body
        assert "An abstract." in body

    def test_unknown_slug_raises_notfound(self, handler: PaperHandler) -> None:
        with pytest.raises(NotFound):
            handler.get(id="ghost")

    def test_bodiless_overview_steers_to_fetch_state_not_range(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr817803: a stub's overview advertised ``get(id='…~0..5')``
        ("read the first 6 chunks") — a call that could only NotFound,
        and agents re-ran it after the refusal. A bodiless paper's next
        steps steer to the fetch state instead."""
        _seed_paper(store, blocks=[])
        body = handler.get(id="wang2020state").body
        assert "0 blocks" in body
        assert "~0..5" not in body
        pa = record_handle(store, "wang2020state")
        assert f"{render_verb('get', None, id=str(pa), view='status')}" in body
        # The steered call executes on the bodiless paper.
        status = handler.get(id=pa, view="status").body
        assert "fetch status" in status

    def test_no_id_lists_papers(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, slug="aaa", title="Paper A")
        _seed_paper(store, slug="bbb", title="Paper B")
        resp = handler.get()
        assert "2 papers" in resp.body
        # Total corpus depth in the header (#38683): two papers, four
        # body chunks each from ``_seed_paper`` → 8 chunks.
        assert "(8 chunks)" in resp.body
        assert record_handle(store, "aaa") in resp.body
        assert record_handle(store, "bbb") in resp.body

    def test_no_id_no_papers(self, handler: PaperHandler) -> None:
        resp = handler.get()
        assert "no papers ingested" in resp.body

    def test_paper_card_ignores_retired_context_stamp(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref_id = _seed_paper(store, slug="ctxa")
        store.update_ref(
            ref_id,
            meta_patch={
                "abstract": "Publisher abstract on nitrate.",
                "context_sentence": "Legacy context about nitrate.",
                "context_sentence_ok": {"v": 1, "at": "2026-11-12T04:30:00Z"},
                "context_sentence_failed": True,
                "context_sentence_no_abstract": True,
            },
        )
        body = handler.get(id="ctxa").body
        assert "Publisher abstract on nitrate." in body
        assert "Legacy context about nitrate." not in body
        assert "context_sentence" not in body


# ---------------------------------------------------------------------------
# Views: abstract / toc / bibtex / ris / endnote
# ---------------------------------------------------------------------------


class TestViews:
    def test_abstract(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, abstract="A long-form abstract here.")
        resp = handler.get(id="wang2020state", view="abstract")
        # The abstract view now carries a slug header, the title in
        # italics, and a Next: trailer so the caller knows which paper
        # they're reading and where to drill next. (MCP critic NIT.)
        assert "A long-form abstract here." in resp.body
        assert resp.body.startswith("# wang2020state - abstract")
        assert "Next:" in resp.body

    def test_abstract_missing(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, abstract="")
        resp = handler.get(id="wang2020state", view="abstract")
        assert "no abstract" in resp.body

    def test_abstract_missing_on_bodiless_paper_steers_to_fetch_state(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr817803: the no-abstract trailer advertised ``~0..5`` ("often
        include the abstract") even with no body — on a stub that call
        could only NotFound."""
        _seed_paper(store, abstract="", blocks=[])
        body = handler.get(id="wang2020state", view="abstract").body
        assert "no abstract" in body
        assert "~0..5" not in body
        pa = record_handle(store, "wang2020state")
        assert f"{render_verb('get', None, id=str(pa), view='status')}" in body

    def test_meta_view_reads_as_the_overview(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr551843: agents reach for ``view='meta'`` wanting the
        bibliographic card — the overview *is* that card, so it aliases."""
        _seed_paper(store)
        resp = handler.get(id="wang2020state", view="meta")
        plain = handler.get(id="wang2020state")
        assert resp.body == plain.body
        assert "Nature, 2020" in resp.body

    def test_raw_view_renders_and_meta_still_aliases_overview(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store)
        slug = "wang2020state"

        raw = handler.get(id=slug, view="raw")
        assert raw.body.startswith(f"# raw paper {slug}\n")
        assert "year: 2020" in raw.body
        assert handler.get(id=slug, view="meta").body == handler.get(id=slug).body

    def test_status_view_single_id(self, store: Store, handler: PaperHandler) -> None:
        """gr635828: callers kept guessing ``view='status'`` on a
        single-id get — the batch get and ``search(view='status')``
        doors already advertised the name. Serve the same one-row
        fetch-state table instead of refusing 'unknown view'."""
        a = _seed_paper(store, slug="paper-a", title="Alpha")
        resp = handler.get(id=f"pa{a}", view="status")
        assert "fetch status — 1 ids -> 1 papers" in resp.body
        assert f"pa{a}" in resp.body

    def test_toc(self, store: Store, handler: PaperHandler) -> None:
        """F20 (superseded): view='toc' renders a flat
        per-chunk keyword table — one TOON row per chunk — off the
        ``chunks.keywords`` discovery layer, not a heading hierarchy."""
        _seed_paper(store, blocks=["Block A", "Block B", "Block C"])
        resp = handler.get(id="wang2020state", view="toc")
        body = resp.body
        # Header counts chunks (F20 renamed the old "N blocks" count).
        assert "TOC" in body
        assert "3 chunks" in body
        # TOON table with one row per chunk. Keyword cells are empty
        # until the chunk_keywords worker runs (not run in this seed),
        # so we assert on the stable per-chunk handle suffixes.
        assert "keywords}" in body
        for pos in range(3):
            assert f"~{pos}" in body

    def test_toc_is_flat_not_hierarchical(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """F20 superseded the old persistent discovery layer's H1/H2 hierarchy: heading-like
        blocks no longer produce indented ■-marked sections. Every
        chunk is a flat TOON row — this guards that the hierarchy
        renderer stays retired."""
        _seed_paper(
            store,
            blocks=[
                "abstract text",
                "■ **INTRODUCTION**",
                "intro body",
                "■ **METHODS**",
                "**Materials**",
                "materials body",
                "■ **RESULTS**",
                "results body",
            ],
        )
        resp = handler.get(id="wang2020state", view="toc")
        body = resp.body
        assert "TOC" in body
        assert "8 chunks" in body
        # Flat: one row per chunk, addressed by handle suffix.
        for pos in range(8):
            assert f"~{pos}" in body
        # No heading-hierarchy markers from the retired discovery-layer renderer.
        assert "■ INTRODUCTION" not in body
        assert "■ METHODS" not in body

    def test_toc_drilldown_via_id(self, store: Store, handler: PaperHandler) -> None:
        """`get(id='slug~A..B/toc')` returns a TOC scoped to the range —
        range-scoping survived the F20 rewrite; only chunks inside the
        range render."""
        _seed_paper(
            store,
            blocks=[
                "■ **INTRO**",
                "intro body",
                "■ **METHODS**",
                "method body 1",
                "method body 2",
                "■ **RESULTS**",
                "result body",
            ],
        )
        resp = handler.get(id="wang2020state~2..4/toc")
        body = resp.body
        # Range label appears in header and the scope is honoured:
        # only chunks 2..4 render, 0..1 and 5..6 are excluded.
        assert "~2..4" in body
        assert "3 chunks" in body
        for pos in (2, 3, 4):
            assert f"~{pos}" in body
        assert "~0" not in body
        assert "~1" not in body
        assert "~5" not in body
        assert "~6" not in body

    def test_bibtex(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store)
        resp = handler.get(id="wang2020state", view="bibtex")
        b = resp.body
        assert "@article{wang2020state," in b
        assert "title = {State of the art in nitrate reduction}" in b
        assert "author = {Wang, Q.}" in b
        assert "year = {2020}" in b
        assert "journal = {Nature}" in b
        assert "doi = {10.1/x}" in b

    def test_ris(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store)
        resp = handler.get(id="wang2020state", view="ris")
        b = resp.body
        assert b.startswith("TY  - JOUR")
        assert "TI  - State of the art in nitrate reduction" in b
        assert "AU  - Wang, Q." in b
        assert "PY  - 2020" in b
        assert "DO  - 10.1/x" in b
        assert b.rstrip().endswith("ER  -")

    def test_endnote(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store)
        resp = handler.get(id="wang2020state", view="endnote")
        b = resp.body
        assert "%0 Journal Article" in b
        assert "%T State of the art in nitrate reduction" in b
        assert "%A Wang, Q." in b
        assert "%R 10.1/x" in b

    def test_unknown_view_raises(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store)
        # Phase F validates view= against per-kind enum and raises
        # BadInput rather than Unsupported; either is a clean
        # rejection, but the v2 enum-validation path picked BadInput
        # so the agent gets the accepted-views list in the same
        # error envelope.
        with pytest.raises((Unsupported, BadInput)):
            handler.get(id="wang2020state", view="nope")

    def test_view_path_in_id(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store)
        resp = handler.get(id="wang2020state/cite/bib")
        assert "@article" in resp.body

    def test_bibliography_headline_hint_interpolates_first_citation(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``get(kind='citation', id=<N>)`` was an unquoted angle
        placeholder — a SyntaxError, not even a valid template. The
        table above always carries a real ``citation:<id>`` value;
        interpolate it as a literal instead."""
        from precis.handlers.citation import CitationHandler

        _seed_paper(store, slug="cited2024", title="Cited Paper")
        cite_handler = CitationHandler(hub=Hub(store=store))
        put_resp = cite_handler.put(
            text="A claim from the cited paper",
            source_handle="cited2024~0",
            source_quote="the paper actually says this",
            verifier_confidence=0.9,
            # ``_render_bibliography`` walks the ``cites`` link, which
            # only gets wired when ``link=``/``rel=`` are passed —
            # ``source_handle=`` alone does not create it.
            link="paper:cited2024",
            rel="cites",
        )
        m = re.search(r"created citation id=(\d+)", put_resp.body)
        assert m is not None, put_resp.body
        citation_id = int(m.group(1))

        out = handler.get(id="cited2024", view="bibliography").body
        assert f"citation:{citation_id}" in out
        assert '"id": "<N>"' not in out
        assert f"{render_verb('get', 'citation', id=citation_id)}" in out

        hints = extract_hints(out)
        assert hints
        for hint in hints:
            verb, _kwargs = parse_hint(hint)  # must not raise
            assert verb == "get"

    def test_list_view_open_hint_interpolates_first_handle(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``get(id='pa<id>')`` was an unresolvable placeholder on the
        ``get()`` (no id=) list view;
        interpolate the first listed ref's real handle, mirroring the
        fix already applied to ``_paper_search.py``'s equivalent
        affordance."""
        _seed_paper(store, slug="listed2024", title="Listed Paper")
        out = handler.get().body
        top_handle = record_handle(store, "listed2024")
        assert "id='pa<id>'" not in out
        assert f"{render_verb('get', None, id=str(top_handle))}" in out

        def _dispatch(verb: str, kwargs: dict[str, Any]) -> Any:
            kwargs.pop("kind", None)
            return (
                handler.search(**kwargs) if verb == "search" else handler.get(**kwargs)
            )

        assert_hints_round_trip(out, _dispatch)


# ---------------------------------------------------------------------------
# view='authors' — the paper_authors byline table (docs/backlog/
# precis.utils.authors module docstring)
# ---------------------------------------------------------------------------


class TestAuthorsView:
    def test_no_authors_on_file_hints_edit(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref = store.insert_ref(kind="paper", slug="noauthors2024", title="T")
        out = handler.get(id=ref.id, view="authors").body
        assert "no authors on file" in out
        assert 'create {"path": "paper/edit"' in out
        assert '"authors":' in out

    def test_renders_orcid_openalex_scholar_links_and_verified_tick(
        self, store: Store, handler: PaperHandler
    ) -> None:
        # The oi<id> ORCID node the author row's ``orcid`` cross-links to
        # via ``ref_identifiers`` (cite_key = 'orcid:<iD>').
        orcid_node = store.insert_ref(
            kind="orcid",
            slug="orcid:0000-0002-1825-0097",
            title="Bryan R. Goldsmith",
        )
        ref_id = _seed_paper(
            store,
            slug="goldsmith2024",
            doi="10.1234/goldsmith",
            authors=[
                {
                    "given": "Bryan R.",
                    "family": "Goldsmith",
                    "orcid": "0000-0002-1825-0097",
                    "openalex_author_id": "A123",
                },
            ],
        )
        with store.pool.connection() as conn:
            conn.execute(
                "UPDATE paper_authors SET verified_at = now() "
                "WHERE ref_id = %s AND position = 1",
                (ref_id,),
            )

        out = handler.get(id=ref_id, view="authors").body

        assert "Bryan R. Goldsmith" in out
        assert "https://orcid.org/0000-0002-1825-0097" in out
        node_handle = handle_registry.format_handle("orcid", orcid_node.id)
        assert node_handle in out
        assert "https://openalex.org/A123" in out
        assert "scholar.google.com/scholar?q=" in out
        assert "verified" in out
        # Paper-level Scholar lookup prefers the DOI.
        assert "scholar_lookup?doi=10.1234" in out

    def test_unsplit_row_falls_back_to_name_raw(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref_id = _seed_paper(store, slug="hamid2024", authors=[{"name": "Aabid Hamid"}])
        out = handler.get(id=ref_id, view="authors").body
        assert "Aabid Hamid" in out


# ---------------------------------------------------------------------------
# Chunk selectors
# ---------------------------------------------------------------------------


class TestChunks:
    def test_single_chunk(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, blocks=["intro", "methods", "results"])
        resp = handler.get(id="wang2020state~1")
        assert chunk_handle(store, "wang2020state", ord=1) in resp.body
        assert "methods" in resp.body
        assert "intro" not in resp.body

    def test_chunk_range(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, blocks=["a", "b", "c", "d"])
        resp = handler.get(id="wang2020state~1..2")
        # Block 1 + 2 contents are rendered with their (handle) headings.
        assert f"# {chunk_handle(store, 'wang2020state', ord=1)}" in resp.body
        assert f"# {chunk_handle(store, 'wang2020state', ord=2)}" in resp.body
        assert "b" in resp.body and "c" in resp.body
        # Block 3 is NOT rendered as a body chunk — only referenced in
        # the Next: hint as the suggested next read.
        assert f"# {chunk_handle(store, 'wang2020state', ord=3)}" not in resp.body
        # Trimmed trailer (2026-05-04 token-budget fix): forward
        # range + full TOC + BibTeX. ``previous chunk`` and
        # ``TOC of this range`` were dropped — the former is rarely
        # the right move when reading forward; the latter is usually
        # one section header for a small range and wastes tokens in
        # every chunk response.
        assert "Next:" in resp.body
        assert "next chunk" in resp.body  # matches "next chunk" or "next N chunks"
        assert "full TOC" in resp.body
        assert "TOC of this range" not in resp.body
        assert "previous chunk" not in resp.body

    def test_chunk_range_past_the_last_names_count_and_valid_range(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr547805: ``get(id='…~70..79')`` past the last block names how
        many blocks the paper has, the valid range, and a working
        ``next=`` — a probe kept stepping ~80..89, ~90..99 on each
        refusal."""
        _seed_paper(store, blocks=["a", "b", "c"])
        with pytest.raises(NotFound) as exc:
            handler.get(id="wang2020state~70..79")
        assert "no blocks in wang2020state for range ~70..79" in str(exc.value)
        assert "3 blocks" in str(exc.value) and "valid: ~0..2" in str(exc.value)
        nxt = str(exc.value.next)
        pa = record_handle(store, "wang2020state")
        assert (
            f"{render_verb('get', None, id=f'{pa}~0..2')}" in nxt
            and '"view": "toc"' in nxt
        )

    def test_chunk_range_past_the_last_on_find_in_ref(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Same refusal through the find-in-ref path (``q=`` on a ranged
        id) — one shared helper shapes both."""
        _seed_paper(store, blocks=["a", "b", "c"])
        with pytest.raises(NotFound) as exc:
            handler.get(id="wang2020state~70..79", q="nitrate")
        assert "3 blocks" in str(exc.value) and "valid: ~0..2" in str(exc.value)

    def test_chunk_range_on_bodyless_stub_points_at_fetch_status(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr817805: ``get(id='pa<N>~0..5')`` on a stub (no body chunks)
        sent callers to ``view='toc'`` — a "no chunks yet" dead end —
        and four sessions re-probed the same range. The miss now names
        ``view='status'``, which answers stub/card-only + last fetch
        outcome."""
        ref_id = _seed_paper(store, blocks=[])
        pa = f"pa{ref_id}"
        with pytest.raises(NotFound) as exc:
            handler.get(id=f"{pa}~0..5")
        assert "has no body blocks" in str(exc.value)
        nxt = str(exc.value.next)
        assert f"{render_verb('get', None, id=str(pa), view='status')}" in nxt
        assert '"view": "toc"' in nxt

    def test_overview_on_bodyless_stub_advertises_status_not_a_dead_read(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr817805: the overview's Next block taught
        ``get(id='pa<N>~0..5')`` even on a ref with no body chunks —
        a call that deterministically ``NotFound``s. A stub gets the
        fetch-state read instead, and the budget hint drops the range
        recipe."""
        ref_id = _seed_paper(store, blocks=[])
        pa = f"pa{ref_id}"
        body = handler.get(id=pa).body
        assert "0 blocks" in body
        assert f"{pa}~0..5" not in body
        assert f"{render_verb('get', None, id=str(pa), view='status')}" in body
        assert "~<a>..<b>" not in (handler.get(id=pa).result_budget_hint or "")
        # The advertised call answers on the stub — names the state.
        status = handler.get(id=pa, view="status").body
        assert "stub" in status

    def test_chunk_header_shows_the_ordinal(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr520328: a bare ``pc<id>`` chunk handle hides its ordinal,
        so ``~N..M`` range reads were guessed from ids; each ``#``
        header now prints ``<handle> ~<ord>``."""
        _seed_paper(store, blocks=["a", "b", "c", "d"])
        resp = handler.get(id="wang2020state~1..2")
        assert f"# {chunk_handle(store, 'wang2020state', ord=1)} ~1" in resp.body
        assert f"# {chunk_handle(store, 'wang2020state', ord=2)} ~2" in resp.body

    def test_single_chunk_promotes_context_search_and_range(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Single-block reads (the typical landing from a search hit)
        must NOT advertise ``next chunk: ~N+1`` as the primary
        follow-up — and must lead with the focused-context read, not a
        whole-document detour.

        Pre-fix, the trailer's first hint was ``next chunk: ~N+1``,
        which trained a linear ~N → ~N+1 → ~N+2 paging scan. Observed
        in the dopamine-modulation runner on 2026-05-04: the worker
        read gerfen2011~13 through ~21 across ~10 LLM turns
        (~3 min/turn = 30 min wall-clock) when a single
        ``search(scope=...)`` or ``view='toc'`` would have finished
        in one turn.

        gr621056: a reader already holding a body chunk gets its
        ``extent='fisheye'`` context read first — the whole-paper TOC
        demoted to the map/fallback row, not the required waypoint.
        Post-fix, single-block trailers order:

          1. chunk ``extent='fisheye'`` — the passage in its context
          2. in-paper ``search(scope=...)`` — fused lexical+embedding
          3. forward range (``~N+1..N+5``), NOT single ``~N+1``
          4. ``view='toc'`` — the whole-document map
        """
        _seed_paper(store, blocks=[f"para {i}" for i in range(20)])
        resp = handler.get(id="wang2020state~3")
        assert "Next:" in resp.body
        trailer = resp.body.split("Next:", 1)[1]
        _pa = record_handle(store, "wang2020state")
        _pc = chunk_handle(store, "wang2020state", ord=3)
        # Lead: the focused-context read on the chunk just read.
        assert f"{render_verb('get', None, id=str(_pc), extent='fisheye')}" in trailer
        assert trailer.index('"extent": "fisheye"') < trailer.index(
            'search {"t": "paper"'
        )
        # Preserved: in-paper semantic search for the nonlocal question.
        assert (
            f"{render_verb('search', 'paper', q='your query', scope=str(_pa))}"
            in trailer
        )
        # Forward read is a 5-block absolute range anchored on the same
        # record handle as the other trailer hints — verifiable at a
        # glance from the response itself (read ~3 → next is ~4..8) —
        # not the opaque relative form ``pc<id>+1..5``.
        assert f"{render_verb('get', None, id=f'{_pa}~4..8')}" in trailer
        assert "+1.." not in trailer
        # Demoted: the whole-paper TOC sits below the forward read.
        assert f"{render_verb('get', None, id=str(_pa), view='toc')}" in trailer
        assert trailer.index("~4..8") < trailer.index('"view": "toc"')
        # And the bare-block legacy hint is NOT the primary follow-up.
        assert (
            'next chunk: get {"path": "paper/get", "id": "wang2020state~4"}'
            not in resp.body
        )

    def test_chunk_trailer_hints_round_trip(
        self,
        store: Store,
        handler: PaperHandler,
        runtime_with_store: PrecisRuntime,
    ) -> None:
        """Every ``get(...)`` the chunk-read trailer advertises must
        execute, and the forward hint must land on exactly the chunks
        after the range just read. A trailer hint that errors — or
        silently fetches the wrong span — trains callers into retry
        loops, and nothing else checks the advertised call actually
        works (prior assertions were substring-presence only).

        Hints go through the real dispatcher, not ``handler.get`` —
        the dispatcher owns ``extent=`` routing, so a handler-level
        ``**kwargs`` acceptance is no proof an advertised eye call
        works (gr621056)."""
        _seed_paper(store, blocks=[f"para {i}" for i in range(10)])
        resp = handler.get(id="wang2020state~2..4")
        trailer = resp.body.split("Next:")[-1]
        hints = [
            (trailer[start:end], {"path": path, **params})
            for (start, end), tool, path, params in extract(trailer)
            if tool == "get"
        ]
        assert hints, "trailer advertised no get hints"
        # A range read asked for its own context — the single-focus
        # gate keeps the chunk fisheye out of its trailer.
        assert '"extent": "fisheye"' not in trailer

        def legacy_get(call: dict[str, Any]) -> dict[str, Any]:
            routed = to_legacy("get", call)
            assert not isinstance(routed, Refusal), routed
            verb, kwargs = routed
            assert verb == "get"
            return kwargs

        for hint, call in hints:
            kwargs = legacy_get(call)
            out, err = runtime_with_store.dispatch_with_status("get", kwargs)
            assert not err, f"advertised hint {hint!r} failed: {out}"
        # The forward hint specifically: read ~2..4 → next 3 are 5..7.
        forward = next(call for hint, call in hints if ".." in hint)
        kwargs = legacy_get(forward)
        body, err = runtime_with_store.dispatch_with_status("get", kwargs)
        assert not err
        for o in (5, 6, 7):
            assert f"# {chunk_handle(store, 'wang2020state', ord=o)}" in body
        assert f"# {chunk_handle(store, 'wang2020state', ord=8)}" not in body

    def test_single_chunk_fisheye_hint_keeps_the_center(
        self,
        store: Store,
        handler: PaperHandler,
        runtime_with_store: PrecisRuntime,
    ) -> None:
        """gr621056 acceptance: follow the emitted scalar hint through
        the real dispatcher — the requested center survives verbatim
        with its cluster context. The explicit ``kind='paper'`` form
        renders the same split. A batch ``id=[...]`` is one combined
        eye over both centers (gr659493); the scalar trailer still
        advertises the scalar form only."""
        _seed_paper(store, blocks=[f"para {i}" for i in range(10)])
        resp = handler.get(id="wang2020state~3")
        pc = chunk_handle(store, "wang2020state", ord=3)
        m = re.search(
            r'get \{"path": "paper/get", "id": "[^"]+", "extent": "fisheye"\}',
            resp.body,
        )
        assert m is not None, f"no fisheye hint in trailer:\n{resp.body}"
        verb, kwargs = parse_hint(m.group(0))
        assert verb == "get" and kwargs["id"] == pc
        # Bare pc handle — the eye keeps the requested chunk verbatim.
        out, err = runtime_with_store.dispatch_with_status("get", kwargs)
        assert not err, out
        assert f"▸ {pc}" in out  # the eye chunk, marked
        assert "para 3" in out  # its verbatim text
        assert "— cluster —" in out  # the neighbourhood around it
        # Explicit kind= form renders the same center.
        out2, err2 = runtime_with_store.dispatch_with_status(
            "get", {"kind": "paper", "id": pc, "extent": "fisheye"}
        )
        assert not err2 and f"▸ {pc}" in out2
        # Batch + extent renders one combined eye with both centers
        # marked verbatim (gr659493, td760288).
        pc0 = chunk_handle(store, "wang2020state", ord=2)
        out3, err3 = runtime_with_store.dispatch_with_status(
            "get", {"kind": "paper", "id": [pc0, pc], "extent": "fisheye"}
        )
        assert not err3, out3
        assert "(batch, extent='fisheye')" in out3
        assert f"▸ {pc0}" in out3 and f"▸ {pc}" in out3
        assert "para 2" in out3 and "para 3" in out3
        assert "id=[" not in resp.body

    def test_card_variant_chunk_fetch(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr334152: ``get(id='pc<id>')`` for a synthetic card-variant
        chunk (``ord<0``) must return the card, not "unparseable chunk
        selector after ~: -1". ``list_chunks_for_ref`` deliberately
        excludes ``ord<0`` (a body range shouldn't pick up derived
        search chunks) — a single exact-ord card fetch must route
        around that exclusion instead of failing."""
        ref_id = _seed_paper(store, blocks=["intro", "methods"])
        card_id = store.chunks.upsert_card_combined(ref_id, "Title\n\nAbstract text.")
        h = handle_registry.format_handle("paper", card_id, chunk=True)
        resp = handler.get(id="wang2020state~-1")
        assert h in resp.body
        assert "Abstract text." in resp.body
        # ord>=0 body chunks are unaffected by the ord<0 branch.
        resp0 = handler.get(id="wang2020state~0")
        assert "intro" in resp0.body

    def test_chunk_out_of_range_404s(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, blocks=["a"])
        with pytest.raises(NotFound):
            handler.get(id="wang2020state~99")

    def test_chunk_view_combo_rejected_for_non_toc(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Phase 3.5: ``~N..M`` may combine with ``view='toc'`` (drill-down)
        but not with other views \u2014 there's no sensible meaning for a
        range-scoped citation, abstract, or single-chunk view."""
        _seed_paper(store)
        with pytest.raises(BadInput, match="cannot combine"):
            handler.get(id="wang2020state~0", view="bibtex")
        with pytest.raises(BadInput, match="cannot combine"):
            handler.get(id="wang2020state~0", view="abstract")

    def test_chunk_view_combo_error_names_ref_level_call(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The rejection's ``next:`` must name the call that does what the
        caller wanted — the ref-level view without the selector — not just
        the range-scoped toc form (24h mining: ``pc<id>`` + view='abstract'
        was a recurring dead end)."""
        ref_id = _seed_paper(store)
        with pytest.raises(BadInput, match="cannot combine") as exc:
            handler.get(id="wang2020state~0", view="abstract")
        nxt = exc.value.next
        assert isinstance(nxt, str)
        assert f"{render_verb('get', None, id=f'pa{ref_id}', view='abstract')}" in nxt

    def test_fisheye_center_marks_a_long_chunk_cut(
        self, store: Store, runtime_with_store: PrecisRuntime
    ) -> None:
        """The chunk fisheye's center is verbatim only up to
        ``_VERBATIM_CAP`` (4,000 chars) — a longer block's head must not
        pass for the whole. A cut center tails with the ``cut:`` marker
        naming the call that returns it whole; ``get(id='pc<id>')`` is
        that call — the read precis-check-source-help requires before
        judging evidence."""
        tail = "LONGCHUNKTAIL only the full read shows this"
        long_text = "lead paragraph filler. " * 200 + tail
        _seed_paper(store, blocks=["a", "b", long_text, "d"])
        pc = chunk_handle(store, "wang2020state", ord=2)
        out, err = runtime_with_store.dispatch_with_status(
            "get", {"id": pc, "extent": "fisheye"}
        )
        assert not err, out
        assert f"▸ {pc}" in out
        assert tail not in out  # the center is a head, not the block
        assert f"cut: 4000 of {len(long_text)} chars" in out
        assert f"full body: {render_verb('get', 'paper', id=str(pc))}" in out
        # The named call is the read the skill requires — it returns the
        # whole block, tail included.
        full, err = runtime_with_store.dispatch_with_status("get", {"id": pc})
        assert not err
        assert tail in full

    def test_pa575811_reading_eval(
        self, store: Store, runtime_with_store: PrecisRuntime
    ) -> None:
        """gr621056 acceptance: the pa575811 dogfood route replayed on a
        same-shape seeded paper — 162 chunks, ~90 kB of body, keywords on
        ~3/4 of chunks so the clusterer folds most of the body into one
        giant cluster (prod showed a single ``~21..156 / 74 kB`` row).

        Two routes through the real dispatcher to the same evidence read:

        * the route the old hints taught (what the dogfood session
          actually ran): ``get(pc)`` → ``get(pa, view='toc')`` → the
          ``~73..77`` evidence range;
        * the route the new hints lead with: ``get(pc,
          extent='fisheye')`` → the same ``~73..77`` range.

        Meters (context-navigation spec §1): hops = read calls, total
        result bytes = Σ body bytes. Evidence correctness is held —
        both routes must surface the gold block's full text. The
        measured claim: the fisheye route drops the whole-map hop while
        its neighbourhood stays *bounded* (the in-cluster preview window
        plus ``⋯ N more ⋯`` collapse tails) — never an unbounded dump
        traded for the saved TOC call.
        """
        ref_id = _seed_pa575811_like(store)
        pa = f"pa{ref_id}"
        pc = chunk_handle(store, "moglich-bph", ord=75)
        gold = "opposite signalling states"

        def run(calls: list[tuple[str, dict[str, Any]]]) -> tuple[int, int, str]:
            bodies = [runtime_with_store.dispatch(verb, args) for verb, args in calls]
            return (
                len(calls),
                sum(len(b.encode("utf-8")) for b in bodies),
                "".join(bodies),
            )

        # The dogfood entry: a scoped search surfaces the hit's pc handle.
        entry: list[tuple[str, dict[str, Any]]] = [
            ("search", {"kind": "paper", "q": "phytochrome red light", "scope": pa})
        ]
        toc_hops, toc_bytes, toc_out = run(
            entry
            + [
                ("get", {"id": pc}),
                ("get", {"id": pa, "view": "toc"}),
                ("get", {"id": f"{pa}~73..77"}),
            ]
        )
        fe_hops, fe_bytes, fe_out = run(
            entry
            + [
                ("get", {"id": pc, "extent": "fisheye"}),
                ("get", {"id": f"{pa}~73..77"}),
            ]
        )

        # Evidence correctness held: the gold block's full text is in both
        # transcripts — and in the fisheye route it arrives one hop early,
        # verbatim in the center.
        assert gold in toc_out
        assert gold in fe_out
        # Hops: the TOC detour is the call that goes.
        assert fe_hops < toc_hops
        # Bytes: the saved hop is repaid only by the bounded neighbourhood
        # — at most the preview window the constants allow, never the
        # whole-cluster dump.
        bound = (_HOME_BACK + _HOME_FWD + 1) * (_CHUNK_SUMMARY_CAP + 48)
        assert fe_bytes - toc_bytes <= bound, (
            f"fisheye route paid {fe_bytes - toc_bytes}B over the toc route; "
            f"neighbourhood bound is {bound}B"
        )
        # And it is a bound: the giant home cluster collapses its far
        # tails rather than dumping every row.
        assert "⋯" in fe_out and " more " in fe_out


# ---------------------------------------------------------------------------
# Batch get — ``id=[...]`` (gr501175)
# ---------------------------------------------------------------------------


class TestBatchGet:
    def test_batch_summary_one_block_per_id(
        self, store: Store, handler: PaperHandler
    ) -> None:
        a = _seed_paper(store, slug="paper-a", title="Alpha")
        b = _seed_paper(store, slug="paper-b", title="Beta")
        resp = handler.get(id=[f"pa{a}", "paper-b", "no-such-slug"])
        assert "# 3 papers (batch)" in resp.body
        assert f"pa{a}" in resp.body and "Alpha" in resp.body
        assert f"pa{b}" in resp.body and "Beta" in resp.body
        assert "no-such-slug  not found" in resp.body

    def test_batch_accepts_slugs_handles_and_ref_ids(
        self, store: Store, handler: PaperHandler
    ) -> None:
        a = _seed_paper(store, slug="paper-a", title="Alpha")
        b = _seed_paper(store, slug="paper-b", title="Beta")
        resp = handler.get(id=["paper-a", f"pa{b}", a])
        assert "# 3 papers (batch)" in resp.body
        assert resp.body.count("Alpha") == 2  # slug and bare ref_id both resolve
        assert "Beta" in resp.body

    def test_batch_view_maps_the_single_view(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, slug="paper-a", title="Alpha", abstract="Abs A.")
        _seed_paper(store, slug="paper-b", title="Beta", abstract="Abs B.")
        resp = handler.get(id=["paper-a", "paper-b"], view="abstract")
        assert "Abs A." in resp.body
        assert "Abs B." in resp.body

    def test_batch_status_view_delegates(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr501175's second sample: ``id=[...]`` + ``view='status'`` is
        ``search(view='status', ids=[…])`` asked on the wrong verb — the
        batch routes to the same table."""
        a = _seed_paper(store, slug="paper-a", title="Alpha")
        resp = handler.get(id=[f"pa{a}"], view="status")
        assert "fetch status" in resp.body
        assert f"pa{a}" in resp.body

    def test_batch_chunk_handles_render_chunks(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, slug="paper-a", title="Alpha", blocks=["first", "second"])
        pc0 = chunk_handle(store, "paper-a", ord=0)
        pc1 = chunk_handle(store, "paper-a", ord=1)
        resp = handler.get(id=[pc0, pc1])
        assert "first" in resp.body
        assert "second" in resp.body

    def test_chunk_sidecars_use_handler_store_for_chase_flag(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis import settings

        monkeypatch.setattr(settings, "_STORE", None)
        monkeypatch.setenv("PRECIS_INBOUND_CHASE_ENABLED", "0")
        monkeypatch.setattr(
            "precis.handlers._citer_sidecar.render_citer_sidecar",
            lambda *_args: "verified citation sidecar",
        )
        paper = _seed_paper(store, slug="paper-a", title="Alpha", blocks=["first"])
        settings.set_setting("inbound_chase.enabled", "true", store=store)

        assert "verified citation sidecar" in handler.get(id=f"pa{paper}~0").body

    def test_legacy_glyph_damage_warns_on_the_matching_passage(
        self, store: Store, handler: PaperHandler, runtime_with_store: PrecisRuntime
    ) -> None:
        clean = "The study used 608 samples at 10 mA/cm2 and reported ¼ of them."
        damaged = "The temperature was 2,000 8C and v ¼ 84:68."
        paper = _seed_paper(
            store, slug="legacy-glyph", title="Legacy paper", blocks=[clean, damaged]
        )

        response = handler.get(id=f"pa{paper}~0..1").body
        assert response.count("GLYPH-DAMAGED SOURCE") == 1
        assert response.index(clean) < response.index("GLYPH-DAMAGED SOURCE")
        assert response.index("GLYPH-DAMAGED SOURCE") < response.index(damaged)

        # ``pc`` handles resolve at dispatch level (the handler's
        # ``get`` only parses slug/record forms), so read it through
        # the runtime like a real caller does.
        pc = chunk_handle(store, "legacy-glyph", ord=1)
        out = runtime_with_store.dispatch("get", {"kind": "paper", "id": pc})
        assert "GLYPH-DAMAGED SOURCE" in out
        assert "GLYPH-DAMAGED SOURCE" not in handler.get(id=f"pa{paper}~0").body

    def test_batch_empty_and_cap(self, handler: PaperHandler) -> None:
        with pytest.raises(BadInput, match="empty"):
            handler.get(id=[])
        with pytest.raises(BadInput, match="at most") as exc:
            handler.get(id=["x"] * 51)
        # gr547806: the next= names the batched split verbatim.
        nxt = str(exc.value.next)
        assert f'"id": {json.dumps(["x"] * 50)}' in nxt
        assert '"id": ["x"]' in nxt

    def test_batch_wrong_kind_handle_named(
        self, store: Store, handler: PaperHandler, hub: Hub
    ) -> None:
        _seed_paper(store, slug="paper-a", title="Alpha")
        TodoHandler(hub=hub).put(text="a todo")
        todo_id = store.list_refs(kind="todo", limit=1)[0].id
        with pytest.raises(BadInput, match="todo handle"):
            handler.get(id=["paper-a", f"td{todo_id}"])

    def test_batch_q_maps_find_in_ref(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, slug="paper-a", title="Alpha", blocks=["nitrate here"])
        _seed_paper(store, slug="paper-b", title="Beta", blocks=["unrelated"])
        resp = handler.get(id=["paper-a", "paper-b"], q="nitrate")
        assert "nitrate" in resp.body
        assert "batch find" in resp.body


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class TestSearch:
    @pytest.mark.parametrize("unique_per", ["paper", "chunk"])
    @pytest.mark.parametrize("mode", ["hybrid", "lexical"])
    def test_or_retry_promotes_rare_abstract_term(
        self, store: Store, handler: PaperHandler, unique_per: str, mode: str
    ) -> None:
        rare = _seed_paper(
            store,
            slug="coined-method",
            title="A method for finding paths",
            blocks=["Minima are connected by paths."],
        )
        card = store.chunks.upsert_card_combined(
            rare, "The NEBscape method explores paths."
        )
        for index in range(6):
            _seed_paper(
                store,
                slug=f"common-{index}",
                title="A common result",
                doi=None,
                blocks=["minima hopping nudged elastic band"] * 3,
            )
        response = handler.search(
            q="NEBscape minima hopping nudged elastic band permutation",
            page_size=1,
            unique_per=unique_per,
            mode=mode,
        )
        if unique_per == "paper":
            assert "1 of 7 paper" in response.body
        assert any(
            handle in response.body
            for handle in (f"pc{card}", chunk_handle(store, "coined-method"))
        )

    def test_search_basic(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(
            store,
            slug="paper-a",
            title="A",
            blocks=["nitrate reduction copper"],
        )
        _seed_paper(
            store,
            slug="paper-b",
            title="B",
            blocks=["unrelated text"],
        )
        resp = handler.search(q="nitrate reduction", page_size=5)
        # Default view: one row per paper — the paper's best (here only)
        # hit renders as its pc handle, headline counts papers.
        assert chunk_handle(store, "paper-a") in resp.body
        assert "1 paper" in resp.body
        # The drill shape keeps the per-hit headline.
        resp = handler.search(q="nitrate reduction", page_size=5, unique_per="chunk")
        assert chunk_handle(store, "paper-a") in resp.body
        assert "block hit" in resp.body

    def test_search_scoped(self, store: Store, handler: PaperHandler) -> None:
        _seed_paper(store, slug="aa", title="A", blocks=["nitrate cycle in soil"])
        _seed_paper(store, slug="bb", title="B", blocks=["nitrate cycle in water"])
        resp = handler.search(q="nitrate", scope="aa")
        assert chunk_handle(store, "aa") in resp.body
        assert chunk_handle(store, "bb") not in resp.body

    def test_search_no_q_raises(self, handler: PaperHandler) -> None:
        with pytest.raises(BadInput):
            handler.search(q="")

    def test_search_tags_only_no_q_enumerates(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``search(kind='paper', tags=[...])`` with no ``q=`` must
        enumerate, not raise — precis-paper-tag-axes documents exactly
        this call as the tag-only recipe (gr311340)."""
        tagged_id = _seed_paper(store, slug="tagged-paper", blocks=["alpha"])
        _seed_paper(store, slug="untagged-paper", blocks=["beta"])
        store.add_tag(tagged_id, Tag.open("nitrate-reduction"), set_by="agent")
        resp = handler.search(tags=["nitrate-reduction"])
        assert record_handle(store, "tagged-paper") in resp.body
        assert record_handle(store, "untagged-paper") not in resp.body

    def test_search_studytype_filters_computational_and_measured_papers(
        self, store: Store, handler: PaperHandler
    ) -> None:
        simulated_id = _seed_paper(
            store,
            slug="simulated-paper",
            title="Simulated adsorption isotherms",
            doi="10.1/simulated",
        )
        measured_id = _seed_paper(
            store,
            slug="measured-paper",
            title="Measured adsorption isotherms",
            doi="10.1/measured",
        )
        store.add_tag(
            simulated_id, Tag.closed("STUDYTYPE", "computational"), set_by="system"
        )
        store.add_tag(
            measured_id,
            Tag.closed("STUDYTYPE", "experimental-ensemble"),
            set_by="system",
        )

        simulated = handler.search(tags=["STUDYTYPE:computational"]).body
        measured = handler.search(tags=["STUDYTYPE:experimental-ensemble"]).body
        assert handle_registry.format_handle("paper", simulated_id) in simulated
        assert handle_registry.format_handle("paper", measured_id) not in simulated
        assert handle_registry.format_handle("paper", measured_id) in measured
        assert handle_registry.format_handle("paper", simulated_id) not in measured

    def test_search_tags_only_intersects_ids(
        self, store: Store, runtime_with_store: PrecisRuntime
    ) -> None:
        tagged_handles = []
        for slug in ("selected-alpha", "selected-beta", "outside-cohort"):
            ref_id = _seed_paper(store, slug=slug, doi=None)
            store.add_tag(ref_id, Tag.open("studytype:review"), set_by="system")
            tagged_handles.append(handle_registry.format_handle("paper", ref_id))
        untagged_id = _seed_paper(store, slug="untagged-selection", doi=None)
        untagged = handle_registry.format_handle("paper", untagged_id)
        selected = [*tagged_handles[:2], untagged]
        kwargs = {"kind": "paper", "tags": ["studytype:review"]}

        body = runtime_with_store.dispatch("search", {**kwargs, "ids": selected})
        assert all(handle in body for handle in tagged_handles[:2])
        assert tagged_handles[2] not in body
        assert untagged not in body

        first_page = runtime_with_store.dispatch(
            "search", {**kwargs, "page_size": 1, "ids": selected}
        )
        assert "of 2" in first_page
        assert f'"ids": {json.dumps(selected)}' in first_page
        for ids in ([untagged], ["missing-paper-slug"], []):
            empty = runtime_with_store.dispatch("search", {**kwargs, "ids": ids})
            assert "no paper entries" in empty

    def test_search_stamp_listing_intersects_ids(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr719628: the stamp door consumed only the include channel, so
        ``args={'ids': …}`` on a stamp listing silently widened past the
        named cohort — ids= now folds onto ``include_ref_ids`` ahead of
        every no-q door."""
        keep = _seed_paper(store, slug="stamp-keep", doi=None)
        drop = _seed_paper(store, slug="stamp-drop", doi=None)
        for ref_id in (keep, drop):
            store.update_ref(ref_id, meta_patch={"s2_enriched_at": "2026-11-19"})
        keep_h = handle_registry.format_handle("paper", keep)
        drop_h = handle_registry.format_handle("paper", drop)

        body = handler.search(stamp="s2_enriched_at", ids=[keep_h]).body
        assert keep_h in body and drop_h not in body, body

        empty = handler.search(stamp="s2_enriched_at", ids=["missing-paper-slug"])
        assert "no live paper entries stamped" in empty.body

    def test_search_link_scope_listing_intersects_ids(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr719628: the link-scope door had the same silent drop — a
        linked_from listing combined with ``args={'ids': …}`` returned
        papers outside the requested id set."""
        keep = _seed_paper(store, slug="linked-keep", doi=None)
        drop = _seed_paper(store, slug="linked-drop", doi=None)
        mem = store.insert_ref(kind="memory", slug=None, title="cites both").id
        for target in (keep, drop):
            store.add_link(
                src_ref_id=mem, dst_ref_id=target, relation="related-to", set_by="agent"
            )
        keep_h = handle_registry.format_handle("paper", keep)
        drop_h = handle_registry.format_handle("paper", drop)

        body = handler.search(linked_from="memory", ids=[keep_h]).body
        assert keep_h in body and drop_h not in body, body

    def test_search_tags_only_lowercase_axis_matches_stored_uppercase(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr718845: ``precis-paper-tag-axes`` documents the lowercase
        ``tags=['studytype:conceptual']`` filter while the axis pass
        stores the closed ``STUDYTYPE:conceptual`` row — the documented
        spelling must retrieve the ingested facet."""
        tagged_id = _seed_paper(
            store, slug="conceptual-paper", title="A conceptual", doi="10.1/c"
        )
        store.add_tag(tagged_id, Tag.closed("STUDYTYPE", "conceptual"), set_by="system")
        other_id = _seed_paper(
            store, slug="review-paper-uc", title="A review", doi="10.1/r2"
        )
        store.add_tag(other_id, Tag.closed("STUDYTYPE", "review"), set_by="system")

        resp = handler.search(tags=["studytype:conceptual"])
        assert "A conceptual" in resp.body
        assert "A review" not in resp.body

        by_title = handler.search(title="A conceptual", tags=["studytype:conceptual"])
        assert handle_registry.format_handle("paper", tagged_id) in by_title.body

    def test_search_tags_only_axis_alias_matches_both_stored_spellings(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr718845: a ref carrying the axis row AND the literal
        open-string tag still counts the filter tag once — the AND is
        over input tags, not matched ``(namespace, value)`` rows."""
        both_id = _seed_paper(
            store, slug="both-paper", title="Both spellings", doi="10.1/both"
        )
        store.add_tag(both_id, Tag.closed("STUDYTYPE", "review"), set_by="system")
        store.add_tag(both_id, Tag.open("studytype:review"), set_by="agent")
        open_id = _seed_paper(
            store, slug="open-paper", title="Open only", doi="10.1/open"
        )
        store.add_tag(open_id, Tag.open("studytype:review"), set_by="agent")

        resp = handler.search(tags=["studytype:review"])
        assert "Both spellings" in resp.body
        assert "Open only" in resp.body

    def test_search_tags_only_negated_axis_excludes_both_spellings(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``!studytype:review`` excludes the closed-axis row the same
        way the ``STUDYTYPE:review`` spelling would."""
        tagged_id = _seed_paper(
            store, slug="excluded-paper", title="Excluded review", doi="10.1/ex"
        )
        store.add_tag(tagged_id, Tag.closed("STUDYTYPE", "review"), set_by="system")
        kept_id = _seed_paper(
            store, slug="kept-paper", title="Kept paper", doi="10.1/keep"
        )
        store.add_tag(kept_id, Tag.open("topic-filler"), set_by="agent")

        resp = handler.search(tags=["!studytype:review"])
        assert "Excluded review" not in resp.body
        assert "Kept paper" in resp.body

    def test_search_lowercase_junk_filter_stays_open_tag(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """td731629 review: ``junk:junk`` is NOT a facet alias — the
        lowercase spelling stays an open-tag filter and the default
        ``JUNK:junk`` exclusion still applies (``_junk_exclude``). A
        paper stamped with the closed verdict stays hidden instead of
        feeding a self-contradicting positive-plus-exclusion filter."""
        junked_id = _seed_paper(
            store, slug="junked-paper", title="Junked paper", doi="10.1/junk"
        )
        store.add_tag(junked_id, Tag.closed("JUNK", "junk"), set_by="system")
        open_id = _seed_paper(
            store, slug="open-junk-paper", title="Open junk tag", doi="10.1/oj"
        )
        store.add_tag(open_id, Tag.open("junk:junk"), set_by="agent")

        resp = handler.search(tags=["junk:junk"])
        assert "Open junk tag" in resp.body
        assert "Junked paper" not in resp.body

        # The audit view still needs the uppercase pin — that spelling
        # lifts the default exclusion.
        resp = handler.search(tags=["JUNK:junk"])
        assert "Junked paper" in resp.body
        assert "Open junk tag" not in resp.body

    def test_search_tags_only_offers_no_page_continuation(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr634204: the tags-only listing's trailer raises page_size
        when more entries exist — never a ``page=2`` call the verb
        refuses."""
        for i in range(3):
            rid = _seed_paper(store, slug=f"tagged-{i}", blocks=["beta"])
            store.add_tag(rid, Tag.open("studytype:review"), set_by="system")
        body = handler.search(tags=["studytype:review"], page_size=2).body
        assert " of 3" in body
        assert '"page":' not in body
        assert '"page_size": 4' in body

    def test_search_tags_only_page_size_doubling_clamps_at_cap(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The doubling hint must clamp at the 100-row search cap
        (``tools/core.py`` refuses anything above it): a ``page_size``
        in 51..99 advertises ``page_size=100``, never an over-cap value."""
        for i in range(52):
            rid = _seed_paper(store, slug=f"cap-{i}", blocks=["beta"])
            store.add_tag(rid, Tag.open("studytype:review"), set_by="system")
        body = handler.search(tags=["studytype:review"], page_size=51).body
        assert " of 52" in body
        assert '"page_size": 100' in body
        assert '"page_size": 102' not in body

    def test_search_tags_only_no_matches(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, slug="untagged-paper", blocks=["alpha"])
        resp = handler.search(tags=["never-used-tag"])
        assert "no paper entries tagged" in resp.body

    def test_search_no_q_no_tags_still_raises(self, handler: PaperHandler) -> None:
        # No q= AND no tags= — nothing to enumerate or rank, so this
        # stays a BadInput (unchanged behaviour).
        with pytest.raises(BadInput, match="search requires q= or tags="):
            handler.search()

    def test_search_unknown_scope_raises(self, handler: PaperHandler) -> None:
        with pytest.raises(NotFound):
            handler.search(q="x", scope="nonexistent")

    def test_search_dead_handle_scope_raises_handle_not_slug(
        self, handler: PaperHandler
    ) -> None:
        """gr340059: ``scope=`` shaped like a well-formed handle
        (``pa<id>``) but naming no live ref must say ``handle``, not
        ``slug`` — a bare non-handle string (the case above) is still a
        legitimate ``slug`` miss, but this one never was a slug."""
        with pytest.raises(NotFound, match="paper handle 'pa999999999' not found"):
            handler.search(q="x", scope="pa999999999")

    def test_search_no_hits_lex_only(self, store: Store) -> None:
        # Use a handler without an embedder so we exercise the lex-only
        # path; semantic search would always score nonzero RRF on the
        # closest neighbour even without a lex match.
        lex_only = PaperHandler(hub=Hub(store=store))
        _seed_paper(store, blocks=["alpha"])
        resp = lex_only.search(q="zzqqxx")
        assert "no paper blocks match" in resp.body

    def test_search_doi_miss_routes_to_stub_mint(self, store: Store) -> None:
        """DOI-shaped query that misses should point at minting a paper
        stub (put(kind='paper', doi=...)) rather than suggest a wider
        lexical search that will also miss. Friction fix for the
        shotgun pattern where agents fire 3-5 keyword variants
        trying to find a paper that isn't in the corpus.

        The old headline recovery
        (``put(kind='finding', cited_in='doi:{doi}', ...)``) failed
        100% of the time — ``FindingHandler._resolve_cited_in``
        rejects a bare ``doi:`` outright — and the third row
        (``edit(kind='plaintext', id='./request_doi.md', ...)``) was
        self-labelled legacy and errors without ``PRECIS_ROOT``. Both
        are gone; the headline call is the one that actually works.
        """
        lex_only = PaperHandler(hub=Hub(store=store))
        _seed_paper(store, blocks=["alpha"])
        resp = lex_only.search(q="10.1038/nature10352")
        body = resp.body
        assert "no paper blocks match" in body
        assert "10.1038/nature10352" in body
        # The generic "widen the lexical net" hint should not appear
        # for DOI misses - we know widening won't help.
        assert "widen the lexical net" not in body
        # The deleted rows are gone.
        assert "request_doi.md" not in body
        assert "cited_in='doi:" not in body
        # The headline recovery mints the stub directly — the args=
        # spelling the advertised (slim) schema accepts (gr799613).
        assert 'create {"path": "paper/put", "doi": "10.1038/nature10352"}' in body
        # ``scope={'...': '...'}`` (the ellipsis-dict footgun) is gone too.
        assert "scope={'...': '...'}" not in body

        # Every hint must at least parse — including the two write
        # verbs, which hintcheck's default ``execute_verbs=("get",
        # "search")`` never dispatches (a live ``put`` here would hit
        # S2 for identifier verification).
        hints = extract_hints(body)
        assert hints, "no hints found in the DOI-miss trailer"
        for hint in hints:
            verb, kwargs = parse_hint(hint)  # raises on a hint neither parser reads
            assert verb in ("get", "search", "put")
            if verb == "put" and kwargs.get("kind") == "paper":
                assert kwargs["doi"] == "10.1038/nature10352"

    def test_search_bare_doi_hit_returns_the_paper(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr244678: a bare-DOI ``q=`` for an *already-ingested* paper
        must resolve to that paper — not fall through to block search
        (where a raw DOI string essentially never matches tokenized
        chunk text) and land on the "not in the local corpus" guidance
        for a paper that IS held.
        """
        rid = _seed_paper(
            store,
            slug="ddu099-paper",
            title="A dopamine study",
            doi="10.1093/hmg/ddu099",
            blocks=["Introduction.", "Methods.", "Results."],
        )
        resp = handler.search(q="10.1093/hmg/ddu099")
        body = resp.body
        assert "not in the local corpus" not in body
        assert "no paper blocks match" not in body
        assert handle_registry.format_handle("paper", rid) in body
        # The record callout answers "is this here?" without decoding a
        # block row — reuses the title-introducer's callout mechanism,
        # labelled for a DOI match rather than a title match.
        assert "DOI match" in body

    def test_search_bare_doi_hit_with_no_chunks_still_says_present(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Belt-and-braces (fix 2): a DOI that resolves to a real paper
        with zero readable chunks (a bare stub) must still say the
        paper is already in the corpus — never "not in the local
        corpus", which would invite a duplicate stub mint.
        """
        rid = _seed_paper(
            store,
            slug="chunkless-stub",
            doi="10.1234/chunkless",
            blocks=[],
        )
        resp = handler.search(q="10.1234/chunkless")
        body = resp.body
        assert "not in the local corpus" not in body
        assert "already in the local corpus" in body
        assert handle_registry.format_handle("paper", rid) in body

    def test_search_doi_hit_with_scope_falls_through_but_still_names_it(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Belt-and-braces (fix 2), the other trigger: an extra knob
        (``scope=`` here) declines the short-circuit fast path on
        purpose (the caller is intentionally filtering), and the real
        scoped search then finds nothing (the literal DOI string
        doesn't appear in the *other* paper's blocks) — the empty-hits
        guidance must still say the DOI's paper is already held, not
        "not in the local corpus".
        """
        _seed_paper(
            store,
            slug="ddu099-paper2",
            doi="10.1093/hmg/ddu100",
            blocks=["Introduction."],
        )
        other_id = _seed_paper(
            store, slug="other-scope-paper", blocks=["unrelated body text"]
        )
        resp = handler.search(
            q="10.1093/hmg/ddu100",
            scope=handle_registry.format_handle("paper", other_id),
        )
        body = resp.body
        assert "not in the local corpus" not in body
        assert "already in the local corpus" in body

    def test_search_doi_embedded_in_longer_query_is_unaffected(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Decision (gr244678, part d): the short-circuit is bare-DOI-only
        — a DOI embedded in a longer free-text query is NOT extracted
        and checked; it falls through to the ordinary search path
        unchanged (same as before this fix), since ``_DOI_RE`` is
        anchored ``^...$``.
        """
        _seed_paper(
            store,
            slug="ddu099-paper3",
            doi="10.1093/hmg/ddu099",
            blocks=["Introduction."],
        )
        lex_only = PaperHandler(hub=Hub(store=store))
        resp = lex_only.search(q="see 10.1093/hmg/ddu099 please")
        body = resp.body
        # Not treated as a DOI query at all — no DOI-specific guidance,
        # just the ordinary no-match path (the phrase doesn't literally
        # appear in any seeded block).
        assert "not in the local corpus" not in body
        assert "already in the local corpus" not in body
        assert "no paper blocks match" in body

    def test_search_ordinary_query_unchanged(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Pin: a plain (non-DOI) query's rendering is untouched by the
        DOI short-circuit — the DOI resolution check is a fast no-op
        for the common case.
        """
        _seed_paper(
            store,
            slug="paper-plain",
            title="Plain",
            blocks=["nitrate reduction copper catalyst"],
        )
        resp = handler.search(q="nitrate reduction", page_size=5)
        body = resp.body
        assert "paper" in body
        assert chunk_handle(store, "paper-plain") in body
        assert "DOI match" not in body
        assert "not in the local corpus" not in body

    def test_singleton_hit_no_redundant_trailer(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """MCP critic MINOR-$: ``page_size=1`` against a corpus with many
        matches used to render a two-line nav (``scope=<that slug>``
        + ``+ <salient term>``) that was 46 % of the response and
        100 % redundant — scoping to the only hit's own paper is a
        no-op, and the salient-term hint is moot when the caller
        already has a tight match.

        gr634204: the larger-page "restart" row that replaced them
        advertised ``page=1``, which the verb refuses — so a singleton
        hit now gets no continuation row at all. ``scope=`` with the
        hit's own slug and the long-form salient-term suggestion stay
        absent.
        """
        # Seed multiple papers all matching the same word so a
        # ``page_size=1`` query has many more matches than it returned.
        for slug in ("paper-a", "paper-b", "paper-c", "paper-d"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Paper {slug}",
                blocks=[f"photocatalytic nitrogen reduction in {slug}"],
            )
        # ``unique_per='chunk'`` — the paper-default page sizes rows at
        # 25; the per-hit view keeps the 10-row page this test pins.
        resp = handler.search(q="photocatalytic", page_size=1, unique_per="chunk")
        # Header still announces "1 of N" so the caller knows there
        # are more matches.
        assert " of " in resp.body
        # No continuation row advertises a call the verb refuses.
        assert '"page":' not in resp.body
        # Old: scope=<self> is not suggested, and neither is the
        # salient-term line — both were 100 % redundant on a singleton.
        assert "narrow to blocks inside" not in resp.body
        assert "tighten the query with a hit-specific token" not in resp.body

    def test_multi_hit_keeps_full_nav(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The singleton suppression is *only* for ``len(hits) == 1`` —
        multi-hit pages still get the scope + salient-term suggestions
        because each piece of the nav is genuinely useful when the
        caller has multiple matches to triangulate from."""
        for slug in ("paper-a", "paper-b", "paper-c"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Paper {slug}",
                blocks=[f"photocatalytic reduction in {slug}"],
            )
        resp = handler.search(q="photocatalytic", page_size=2)
        # Two-line nav must still be present.
        assert "narrow to blocks inside" in resp.body
        assert "tighten the query with a hit-specific token" in resp.body

    def test_narrow_scope_hint_names_the_paper_it_targets(
        self, store: Store, runtime_with_store: PrecisRuntime
    ) -> None:
        """The narrow-scope hint's ``pa<id>`` handle is real and
        interpolated, but the results table only
        ever prints ``pc<chunk_id>`` chunk handles — the pa id used to
        appear nowhere else on the page, so a reader had no way to
        confirm what paper the hint actually scopes to (same defect
        class as the fixed ``pc<id>+1..3`` gripe). The description
        column now names the paper by title so the hint is verifiable
        without a follow-up call, and the hint itself still round-trips.

        Dispatches through :class:`PrecisRuntime`, not the bare
        handler, because the results table's OTHER hint
        (``get(id='pc<id>')``, "paste any handle above") is a *chunk*
        handle — only full dispatch's handle-inference rewrites that
        to the handler's native ``slug~ord`` selector; the handler's
        own ``get()`` only resolves *record* handles (``pa<id>``)
        inline (see :func:`resolve_live_slug_ref`).
        """
        for slug in ("paper-a", "paper-b", "paper-c"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Distinctive Title {slug}",
                blocks=[f"photocatalytic reduction in {slug}"],
            )
        # page_size=2 with 3 total hits keeps the multi-hit branch (the
        # singleton-hit branch — page_size=1 — suppresses the narrow-scope
        # hint entirely; see test_singleton_hit_no_redundant_trailer).
        body = runtime_with_store.dispatch(
            "search", {"kind": "paper", "q": "photocatalytic", "page_size": 2}
        )
        # The table above only prints chunk handles.
        assert re.search(r"\bpc\d+\b", body)
        # The description names the top hit's paper by title — pull it
        # out and cross-check against the store rather than assume
        # which of the three seeded papers ranked first.
        m = re.search(r"narrow to blocks inside (pa\d+) \(([^)]*)\)", body)
        assert m is not None, f"narrow-scope hint not found or not verifiable:\n{body}"
        top_handle, shown_title = m.group(1), m.group(2)
        parsed = handle_registry.parse(top_handle)
        assert parsed is not None
        kind, is_chunk, pk = parsed
        ref = store.get_ref(kind=kind, id=pk)
        assert ref is not None and not is_chunk
        assert ref.title == shown_title

        assert_hints_round_trip(body, runtime_with_store.dispatch)

    def test_search_drill_hint_is_the_hit_chunk_fisheye(
        self, store: Store, runtime_with_store: PrecisRuntime
    ) -> None:
        """gr621056: the search-to-chunk teaching point is the focused-
        context read — the first hit's own ``pc`` handle at
        ``extent='fisheye'`` — not a bare verbatim get and not a
        whole-paper TOC detour. The emitted hint names a handle the
        table shows and round-trips through dispatch to the split that
        keeps the hit verbatim."""
        for slug in ("paper-a", "paper-b"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Distinctive Title {slug}",
                blocks=[
                    f"photocatalytic reduction step {i} in {slug}" for i in range(3)
                ],
            )
        body = runtime_with_store.dispatch(
            "search",
            {"kind": "paper", "q": "photocatalytic", "page_size": 3},
        )
        m = re.search(
            r'get \{"path": "paper/get", "id": "(pc\d+)", "extent": "fisheye"\}', body
        )
        assert m is not None, f"no fisheye drill hint:\n{body}"
        pc = m.group(1)
        assert pc in body.split("Next:", 1)[0]  # a handle the table shows
        out, err = runtime_with_store.dispatch_with_status(
            "get", {"id": pc, "extent": "fisheye"}
        )
        assert not err, out
        assert f"▸ {pc}" in out and "photocatalytic" in out
        assert_hints_round_trip(body, runtime_with_store.dispatch)

    def test_search_drill_hint_card_hit_stays_verbatim(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A synthetic card-variant hit (``ord<0`` — title/abstract
        card, no cluster seat) keeps the verbatim ``get(id='pc')``
        drill hint: its fisheye degrades to the whole-doc map and would
        lose the hit itself (gr621056)."""
        ref_id = _seed_paper(store, blocks=["intro", "methods"])
        card_id = store.chunks.upsert_card_combined(ref_id, "Title\n\nAbstract text.")
        card_handle = handle_registry.format_handle("paper", card_id, chunk=True)
        resp = handler.search(q="abstract", page_size=3)
        assert card_handle in resp.body  # the card was the hit
        assert f"{render_verb('get', None, id=str(card_handle))}" in resp.body
        assert "extent='fisheye'" not in resp.body

    # ── exclude= ──────────────────────────────────────────────────

    def test_search_exclude_drops_listed_papers(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``exclude=['slug']`` drops every block of that paper from
        the result set, surfacing the next papers in the rank order.
        This is the canonical "show me hits 6-N" pagination idiom."""
        for slug in ("paper-a", "paper-b", "paper-c"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Paper {slug}",
                blocks=[f"photocatalytic reduction in {slug}"],
                doi=f"10.1/{slug}",
            )
        # Without exclude: all three papers.
        full = handler.search(q="photocatalytic", page_size=10)
        assert "paper-a" in full.body
        assert "paper-b" in full.body
        assert "paper-c" in full.body
        # With exclude: paper-a drops out.
        excluded = handler.search(q="photocatalytic", page_size=10, exclude=["paper-a"])
        assert chunk_handle(store, "paper-a") not in excluded.body
        assert "paper-b" in excluded.body
        assert "paper-c" in excluded.body

    def test_search_exclude_accepts_slug_with_selector(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A copy-pasted hit handle (``slug~38``) in ``exclude=`` is
        normalised to the bare slug. Coarse-only by design — the
        whole paper drops, not just the one block."""
        _seed_paper(
            store,
            slug="paper-a",
            title="A",
            blocks=["photocatalytic copper", "photocatalytic zinc"],
            doi="10.1/paper-a",
        )
        _seed_paper(
            store,
            slug="paper-b",
            title="B",
            blocks=["photocatalytic iron"],
            doi="10.1/paper-b",
        )
        resp = handler.search(
            q="photocatalytic",
            page_size=10,
            exclude=["paper-a~0"],  # copy-pasted handle
        )
        assert chunk_handle(store, "paper-a") not in resp.body
        assert chunk_handle(store, "paper-b") in resp.body

    def test_search_exclude_accepts_doi(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``exclude=['10.1234/x']`` resolves the DOI to a slug before
        the SQL filter, so DOI-form exclude entries work the same as
        slug-form ones."""
        _seed_paper(
            store,
            slug="paper-a",
            title="A",
            blocks=["alpha topic"],
            doi="10.1111/jnc.13915",
        )
        _seed_paper(
            store,
            slug="paper-b",
            title="B",
            blocks=["alpha topic"],
            doi="10.1/b",
        )
        resp = handler.search(
            q="alpha",
            page_size=10,
            exclude=["10.1111/jnc.13915"],
        )
        assert chunk_handle(store, "paper-a") not in resp.body
        assert chunk_handle(store, "paper-b") in resp.body

    def test_search_exclude_silently_drops_stale_slugs(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """An unknown slug in ``exclude=`` is silently dropped — the
        agent's exclude list may carry slugs that no longer resolve
        (renamed, soft-deleted, or just typos), and we'd rather
        quietly skip than fail the whole search.

        Mixed list (one stale + one valid) still excludes the valid
        one, proving the stale entry isn't poisoning the call.
        """
        _seed_paper(
            store,
            slug="paper-a",
            title="A",
            blocks=["alpha topic"],
            doi="10.1/a",
        )
        _seed_paper(
            store,
            slug="paper-b",
            title="B",
            blocks=["alpha topic"],
            doi="10.1/b",
        )
        resp = handler.search(
            q="alpha",
            page_size=10,
            exclude=["does-not-exist", "paper-a"],
        )
        # Valid slug still drops; stale slug is no-op (no error).
        assert chunk_handle(store, "paper-a") not in resp.body
        assert chunk_handle(store, "paper-b") in resp.body

    def test_search_exclude_surfaces_dead_handle(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr340059: unlike a stale bare *slug* (silently dropped, above),
        a dead *handle* (``pa<id>`` shape, no such live ref) in
        ``exclude=`` is a caller-visible mistake — the caller named a
        specific numeric id — so it's surfaced in the response body as a
        warning, not silently swallowed. A live handle in the same list
        still excludes normally."""
        live_id = _seed_paper(
            store,
            slug="paper-a",
            title="A",
            blocks=["alpha topic"],
            doi="10.1/a",
        )
        _seed_paper(
            store,
            slug="paper-b",
            title="B",
            blocks=["alpha topic"],
            doi="10.1/b",
        )
        dead_handle = handle_registry.format_handle("paper", live_id + 999999)
        live_handle = handle_registry.format_handle("paper", live_id)
        resp = handler.search(
            q="alpha",
            page_size=10,
            exclude=[dead_handle, live_handle],
        )
        # Live handle still excludes its paper.
        assert chunk_handle(store, "paper-a") not in resp.body
        assert chunk_handle(store, "paper-b") in resp.body
        # Dead handle is named in the body, not silently dropped.
        assert dead_handle in resp.body
        assert "not found" in resp.body

    def test_search_exclude_accepts_draft_ref_container(
        self, store: Store, handler: PaperHandler, hub: Hub
    ) -> None:
        """``exclude=['dr…']`` drops every paper cited anywhere in that
        draft — the container form, not a bare slug
        (docs/backlog/discovery-exclude-by-container.md)."""
        _seed_paper(
            store,
            slug="paper-a",
            title="A",
            blocks=["photocatalytic reduction in paper-a"],
            doi="10.1/dr-a",
        )
        _seed_paper(
            store,
            slug="paper-b",
            title="B",
            blocks=["photocatalytic reduction in paper-b"],
            doi="10.1/dr-b",
        )
        proj = TodoHandler(hub=hub).put(text="proj", meta={"rotation_root": True})
        m = re.search(r'"id": (\d+)', proj.body)
        assert m is not None, proj.body
        proj_id = int(m[1])
        draft = DraftHandler(hub=hub)
        draft.put(id="exclude-draft", title="Cites paper-a", project=proj_id)
        paper_a_ref = store.get_ref(kind="paper", id="paper-a")
        assert paper_a_ref is not None
        handle_a = handle_registry.format_handle("paper", paper_a_ref.id)
        draft.put(
            id="exclude-draft",
            chunk_kind="paragraph",
            text=f"builds on [{handle_a}]",
            at={"last": True},
        )
        draft_ref = store.get_ref(kind="draft", id="exclude-draft")
        assert draft_ref is not None

        resp = handler.search(
            q="photocatalytic", page_size=10, exclude=[f"dr{draft_ref.id}"]
        )
        assert chunk_handle(store, "paper-a") not in resp.body
        assert chunk_handle(store, "paper-b") in resp.body

    def test_search_exclude_unknown_draft_container_raises_bad_input(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Unlike a stale bare paper slug (silently dropped), a
        caller-named ``dr…`` container that doesn't resolve is a
        visible mistake — it names the offending entry."""
        with pytest.raises(BadInput, match="dr999999"):
            handler.search(q="photocatalytic", page_size=10, exclude=["dr999999"])

    def test_search_exclude_total_header_reflects_remainder(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The ``N of K`` header reports the *remaining* universe
        after exclusion, not the global count. A 7B caller seeing
        ``# 2 of 3`` after dropping one paper knows there's one
        more page worth; ``# 2 of 4`` would over-count and bait the
        agent into a paginate that can't move forward.

        Seeds 4 matching papers so ``page_size=2`` triggers the ``N of K``
        form in both branches (the format collapses to ``# N`` when
        ``total == n_returned``).
        """
        for slug in ("paper-a", "paper-b", "paper-c", "paper-d"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Paper {slug}",
                blocks=[f"alpha topic in {slug}"],
                doi=f"10.1/{slug}",
            )
        # Without exclude: 2 of 4.
        full = handler.search(q="alpha", page_size=2)
        assert " of 4" in full.body
        # With one excluded: 2 of 3 — header subtracts the dropped ref.
        excluded = handler.search(q="alpha", page_size=2, exclude=["paper-a"])
        assert " of 3" in excluded.body
        # And specifically NOT "of 4" — would lie about how much
        # is still paginate-able.
        assert " of 4" not in excluded.body

    def test_search_verbatim_total_header_uses_keyword_count_not_lexical(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr311338: the header's ``N of K`` must come from the universe
        the executed mode actually searched. A ``mode='verbatim'``
        search over blocks that all match lexically, but where only
        SOME carry the KeyBERT keyword pair, must report the smaller
        keyword-containment total — never the bigger lexical FTS one
        (the old bug: header always used ``count_chunks_lexical``
        regardless of mode)."""
        rid = _seed_paper(
            store,
            slug="verb-total",
            blocks=[
                "perovskite oxygen vacancy defect study one",
                "perovskite oxygen vacancy defect study two",
                "perovskite oxygen vacancy defect study three",
                "perovskite oxygen vacancy defect study four",
            ],
        )
        with store.pool.connection() as conn:
            # Only 3 of the 4 lexically-matching blocks carry both
            # keywords — verbatim's true pool is 3, lexical's is 4.
            for ord_ in (0, 1, 2):
                conn.execute(
                    "UPDATE chunks SET keywords = %s WHERE ref_id = %s AND ord = %s",
                    (["perovskite", "vacancy"], rid, ord_),
                )
            conn.commit()

        resp = handler.search(q="perovskite vacancy", mode="verbatim", page_size=2)
        headline = resp.body.split("\n", 1)[0]
        assert "of 3" in headline
        assert "of 4" not in headline

    def test_search_semantic_omits_total_and_gates_steering_rows(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr311338: ``mode='semantic'`` has no honest denominator for
        ANN top-k, so the header must omit "of K" entirely rather than
        fabricate one — and the more-hint gate must still behave
        correctly (open / withhold the steering block) via the probe-
        based ``single_page_has_more`` signal instead. The rows it
        gates never advertise ``page=`` (gr634204)."""
        text = "gr311338 semantic probe unique passage marker"
        _seed_paper(store, slug="sem-probe-a", blocks=[text, text])

        # Exactly page_size matching chunks: no more to offer.
        # (unique_per='chunk': the probe contract this test pins is the
        # per-hit one — paper rows collapse these into one row each.)
        exact = handler.search(q=text, mode="semantic", page_size=2, unique_per="chunk")
        headline = exact.body.split("\n", 1)[0]
        assert " of " not in headline
        assert '"page":' not in exact.body

        # One more matching chunk elsewhere pushes the true pool past
        # page_size — the probe must now open the steering block, still
        # without ever claiming a "of K" total.
        _seed_paper(store, slug="sem-probe-b", blocks=[text])
        overflowing = handler.search(
            q=text, mode="semantic", page_size=2, unique_per="chunk"
        )
        headline2 = overflowing.body.split("\n", 1)[0]
        assert " of " not in headline2
        assert '"page":' not in overflowing.body
        assert "tighten the query with a hit-specific token" in overflowing.body

    def test_search_next_trailer_offers_no_page_continuation(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr634204: when ``total > len(hits)`` the Next: block offers
        only the steering rows — scope=, the per-chunk drill, a
        tightened q=. A ``page=2`` continuation would be refused by the
        verb (search no longer paginates), so it must never be
        advertised."""
        for slug in ("paper-a", "paper-b", "paper-c", "paper-d", "paper-e"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Paper {slug}",
                blocks=[f"photocatalytic reduction in {slug}"],
                doi=f"10.1/{slug}",
            )
        resp = handler.search(q="photocatalytic", page_size=2)
        body = resp.body
        # No pageable continuation is advertised.
        assert '"page":' not in body
        # And the total still surfaces so the agent sees how many remain.
        assert "5 hits" in body or "of 5" in body
        # The steering rows are the offered moves.
        assert "narrow to blocks inside" in body
        assert "see every matching chunk" in body

    def test_search_with_prior_exclude_keeps_filter(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``exclude=`` still works as a hand-skip filter for
        known-irrelevant papers — it isn't advertised in the trailer,
        but a caller passing ``exclude=['paper-a']`` still gets a
        result set without paper-a in it."""
        for slug in ("paper-a", "paper-b", "paper-c", "paper-d"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Paper {slug}",
                blocks=[f"photocatalytic reduction in {slug}"],
                doi=f"10.1/{slug}",
            )
        resp = handler.search(
            q="photocatalytic",
            page_size=2,
            exclude=["paper-a"],
        )
        body = resp.body
        # paper-a was the requested exclude; it must not show up
        # in the result handles.
        assert chunk_handle(store, "paper-a") not in body
        # And at least one of the non-excluded papers' chunk handles is present.
        assert any(chunk_handle(store, f"paper-{ch}") in body for ch in "bcd")

    def test_search_exclude_trailer_singleton_offers_no_continuation(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Singleton-hit branch (``len(hits) == 1``) renders no
        continuation row at all (gr634204): the old page_size widen
        hint advertised ``page=``, which the verb refuses, and the
        singleton branch never rendered an exclude-continuation
        either."""
        for slug in ("paper-a", "paper-b", "paper-c"):
            _seed_paper(
                store,
                slug=slug,
                title=f"Paper {slug}",
                blocks=[f"alpha topic in {slug}"],
                doi=f"10.1/{slug}",
            )
        resp = handler.search(q="alpha", page_size=1, unique_per="chunk")
        body = resp.body
        # No continuation row advertises a call the verb refuses.
        assert '"page":' not in body
        # Singleton branch must not render an exclude continuation.
        assert "exclude=[" not in body


# ── NotFound nearest-match suggestions ─────────────────────────────


class TestNearestMatchSuggestions:
    """Round-2 critic finding: a typo in a paper slug used to surface
    a bare ``[error:NotFound] paper slug 'wang2020stat' not found`` —
    no breadcrumb back to the real slug. The handler now runs a
    ``difflib`` close-match scan over the paper corpus and surfaces
    the top suggestions in the error envelope's ``options:`` line so
    the agent can recover in one step.

    These tests pin three properties:

      1. **Plausible typos surface suggestions.** One-char drops /
         transpositions / single-letter mistakes get a useful ``options:``
         list.
      2. **Far-off queries get NO suggestions.** When the user types a
         topic phrase ("nitrate reduction") into the slug slot, we don't
         clutter the error with random noise. Empty options → no
         ``options:`` line.
      3. **The suggestion path covers all three NotFound emission sites
         (get, search-scope, tag/link).** All three resolve through
         ``_suggest_paper_slugs`` so the experience is uniform.
    """

    def test_typo_in_get_surfaces_close_match(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, slug="wang2020state", title="A")
        with pytest.raises(NotFound) as exc_info:
            handler.get(id="wang2020stat")  # one char short
        # Suggestions appear on the .options field of the error.
        assert exc_info.value.options is not None
        assert "wang2020state" in exc_info.value.options

    def test_typo_in_search_scope_surfaces_close_match(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(
            store, slug="wang2020state", title="A", blocks=["nitrate reduction"]
        )
        with pytest.raises(NotFound) as exc_info:
            handler.search(q="nitrate", scope="wang2020stat")
        assert exc_info.value.options is not None
        assert "wang2020state" in exc_info.value.options

    def test_typo_in_tag_target_surfaces_close_match(
        self, store: Store, handler: PaperHandler
    ) -> None:
        _seed_paper(store, slug="wang2020state", title="A")
        with pytest.raises(NotFound) as exc_info:
            handler.tag(id="wang2020stat", add=["topic:foo"])
        assert exc_info.value.options is not None
        assert "wang2020state" in exc_info.value.options

    def test_far_off_query_emits_no_suggestions(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """When the agent types something that looks like a search query
        rather than a slug typo, we emit NO ``options=`` so the error
        envelope stays clean."""
        _seed_paper(store, slug="wang2020state", title="A")
        with pytest.raises(NotFound) as exc_info:
            handler.get(id="completely-unrelated-topic-string")
        # No spurious suggestions when nothing clears the cutoff.
        assert exc_info.value.options is None

    def test_empty_corpus_emits_no_suggestions(self, handler: PaperHandler) -> None:
        """Defensive: don't crash or fabricate suggestions on an empty
        corpus. The error must still raise cleanly."""
        with pytest.raises(NotFound) as exc_info:
            handler.get(id="anything")
        assert exc_info.value.options is None

    def test_suggestions_capped_to_top_n(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Even with many close-match candidates we surface no more
        than ``_SUGGEST_TOP_N`` (default 3) so the error envelope
        doesn't bloat into a corpus dump."""
        # Seed several slugs that all start with the same prefix.
        for n in range(8):
            _seed_paper(store, slug=f"smith2020paper{n}", title=f"Paper {n}")
        with pytest.raises(NotFound) as exc_info:
            handler.get(id="smith2020paper")  # 8 close matches
        assert exc_info.value.options is not None
        assert len(exc_info.value.options) <= 3

    def test_suggestion_renders_in_error_envelope(
        self, store: Store, hub: Hub, handler: PaperHandler
    ) -> None:
        """End-to-end: the rendered envelope (the string the LLM
        actually sees) must contain the ``options:`` line populated
        with the suggested slug. Regression for the case where the
        suggestion silently lands on .options but then never renders.

        We use the canonical :meth:`PrecisRuntime.render_error` here
        rather than rebuilding the format inline — that's the same
        method the MCP transport layer calls, so testing through it
        catches any future format drift in one place.
        """
        from precis.config import PrecisConfig
        from precis.runtime import PrecisRuntime

        _seed_paper(store, slug="wang2020state", title="A")
        # Build a minimal runtime — we only need the render_error()
        # method, which doesn't touch the hub or config beyond
        # construction. ``PrecisConfig()`` reads env vars / defaults.
        runtime = PrecisRuntime(config=PrecisConfig(), hub=hub)
        try:
            handler.get(id="wang2020stat")
        except NotFound as err:
            envelope = runtime.render_error(err)
        else:
            pytest.fail("expected NotFound")
        assert "options:" in envelope
        assert "wang2020state" in envelope

    def test_hit_never_runs_the_suggestion_scan(
        self,
        store: Store,
        handler: PaperHandler,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """gr674691: the fuzzy-suggestion corpus scan fills ``options=``
        on a ``NotFound`` — an error envelope the happy path never
        reads. Evaluating it eagerly cost a ``list_refs`` fetch over the
        whole paper corpus on EVERY get, so
        ``get(id=[11 cite keys], view='bibtex')`` paid eleven scans in
        one call and never answered inside the client's 300 s. On a
        slug HIT — single, batch-with-view, and the tag/link resolver —
        the suggester must not run at all."""
        _seed_paper(store, slug="wang2020state", title="A")

        def _boom(*a: Any, **kw: Any) -> list[str]:
            pytest.fail("_suggest_paper_slugs ran on a slug hit")
            return []

        monkeypatch.setattr("precis.handlers.paper._suggest_paper_slugs", _boom)
        resp = handler.get(id="wang2020state", view="bibtex")
        assert "@article{wang2020state," in resp.body
        batch = handler.get(id=["wang2020state"], view="bibtex")
        assert "@article{wang2020state," in batch.body
        handler.tag(id="wang2020state", add=["topic:lazy-suggest"])

    def test_miss_still_gets_suggestions_once(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The lazy options= must still fire on a real miss — same
        contract the tests above pin, restated for the callable form."""
        _seed_paper(store, slug="wang2020state", title="A")
        with pytest.raises(NotFound) as exc_info:
            handler.get(id="wang2020stat", view="bibtex")
        assert exc_info.value.options is not None
        assert "wang2020state" in exc_info.value.options


class TestNumericIdTagLink:
    """The web addresses papers by numeric ``ref_id`` (the triage queue's
    "Clear flag" → ``tag(remove=['needs-triage'])`` and the detail page's
    link ops). ``_resolve_paper_slug`` previously stringified the id and
    looked it up as a *cite_key* — a guaranteed miss that raised
    ``NotFound``; the web ``untriage`` route swallows the dispatch error
    and still redirects, so the flag silently never cleared. Pin that a
    numeric id resolves to the live ref for both tag and link.
    """

    def test_tag_remove_by_numeric_id_clears_tag(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref_id = _seed_paper(store, slug="wang2020state")
        store.add_tag(ref_id, Tag.open("needs-triage"), set_by="system")
        assert store.has_tag(ref_id, "OPEN", "needs-triage")

        resp = handler.tag(id=ref_id, remove=["needs-triage"])

        assert "-1 tag" in resp.body
        assert not store.has_tag(ref_id, "OPEN", "needs-triage")

    def test_tag_add_by_numeric_id(self, store: Store, handler: PaperHandler) -> None:
        ref_id = _seed_paper(store, slug="wang2020state")
        handler.tag(id=ref_id, add=["topic:foo"])
        assert store.has_tag(ref_id, "OPEN", "topic:foo")

    def test_numeric_id_as_digit_string(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A digit *string* (FastAPI may stringify path params) resolves
        the same way an int does — slugs are never all-digits."""
        ref_id = _seed_paper(store, slug="wang2020state")
        store.add_tag(ref_id, Tag.open("needs-triage"), set_by="system")
        handler.tag(id=str(ref_id), remove=["needs-triage"])
        assert not store.has_tag(ref_id, "OPEN", "needs-triage")

    def test_unknown_numeric_id_raises_notfound(self, handler: PaperHandler) -> None:
        with pytest.raises(NotFound):
            handler.tag(id=999_999, remove=["needs-triage"])


# ---------------------------------------------------------------------------
# edit() — bibliographic metadata repair (Slice: "fix the editor")
# ---------------------------------------------------------------------------


class TestPaperEdit:
    def test_edit_persists_columns_and_canonicalises_authors(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """edit() writes the year/authors columns (the only write path
        for them) and canonicalises authors via
        :func:`precis.utils.authors.normalize_authors`: an unambiguous
        "Family, Given" string splits, a bare name stays ``{name}``."""
        ref_id = _seed_paper(store, slug="smith2019foo", year=2019)
        handler.edit(
            id=ref_id,
            year=2021,
            authors=["Smith, Jane", "Aristotle"],
            abstract="A repaired abstract.",
        )
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.year == 2021
        assert ref.authors == [
            {"given": "Jane", "family": "Smith"},
            {"name": "Aristotle"},
        ]
        assert ref.meta["abstract"] == "A repaired abstract."

    def test_edit_normalises_legacy_family_given_input(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A ``{family, given}`` author payload (what the web editor
        canonicalises a split name to) passes through unchanged."""
        ref_id = _seed_paper(store, slug="doe2020bar")
        handler.edit(id=ref_id, authors=[{"family": "Doe", "given": "Alice"}])
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.authors == [{"given": "Alice", "family": "Doe"}]

    def test_edit_blank_fields_keep_existing(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Only passed fields change; omitted ones are left untouched."""
        ref_id = _seed_paper(store, slug="wang2020state", title="Original", year=2020)
        handler.edit(id=ref_id, title="New title only")
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.title == "New title only"
        assert ref.year == 2020  # untouched

    def test_edit_replaces_doi_alias(self, store: Store, handler: PaperHandler) -> None:
        """A corrected DOI replaces this ref's alias (vs first-write-wins
        insert), so ``get(id=<new doi>)`` resolves afterwards."""
        ref_id = _seed_paper(store, slug="wang2020state", doi="10.1/old")
        handler.edit(id=ref_id, doi="10.2/new")
        ids = store.identifiers_for_refs([ref_id])[ref_id]
        assert ids["doi"] == "10.2/new"

    def test_edit_doi_empty_string_clears_the_alias(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr353804: ``doi=''`` (explicit empty string) is the door to
        remove a wrong identifier — there was previously no way to
        clear one at all. A follow-up edit setting a fresh DOI on the
        now-cleared ref then succeeds (nothing stale is left behind to
        collide)."""
        ref_id = _seed_paper(store, slug="wang2020state", doi="10.1/wrong")
        resp = handler.edit(id=ref_id, doi="")
        assert "doi cleared" in resp.body
        ids = store.identifiers_for_refs([ref_id])[ref_id]
        assert "doi" not in ids

        handler.edit(id=ref_id, doi="10.2/correct")
        ids = store.identifiers_for_refs([ref_id])[ref_id]
        assert ids["doi"] == "10.2/correct"

    def test_edit_doi_empty_string_does_not_touch_another_refs_doi(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Clearing scopes to rows the target ref actually owns — a ref
        that never held the DOI (because a different ref owns it) has
        nothing to clear, and that other ref's row survives untouched;
        the response is a clean no-op, not an error."""
        owner_id = _seed_paper(store, slug="owner2020paper", doi="10.1/owned")
        other_id = _seed_paper(store, slug="other2020paper", doi="")
        resp = handler.edit(id=other_id, doi="")
        assert "doi cleared" not in resp.body
        ids = store.identifiers_for_refs([owner_id])[owner_id]
        assert ids["doi"] == "10.1/owned"

    def test_edit_doi_empty_string_on_ref_with_no_doi_is_a_noop(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Clearing when there's nothing to clear doesn't raise."""
        ref_id = _seed_paper(store, slug="wang2020state", doi="")
        resp = handler.edit(id=ref_id, doi="")
        assert "doi cleared" not in resp.body
        ids = store.identifiers_for_refs([ref_id])[ref_id]
        assert "doi" not in ids

    def test_edit_requires_a_field(self, store: Store, handler: PaperHandler) -> None:
        ref_id = _seed_paper(store, slug="wang2020state")
        with pytest.raises(BadInput):
            handler.edit(id=ref_id)

    # -- supplement_of: declare an existing record as SI ---------------------

    def test_supplement_of_declares_si(
        self, store: Store, handler: PaperHandler
    ) -> None:
        from precis.store.si_links import SI_RELATION, supplement_parent

        parent = _seed_paper(store, slug="parent2024main", year=2024)
        child = _seed_paper(
            store,
            slug="stray2024si",
            title="stray pdf",
            doi="",
            year=None,
        )
        resp = handler.edit(id=child, supplement_of="parent2024main")
        assert "stray2024si" in resp.body and "cite as parent2024main" in resp.body
        ref = store.fetch_refs_by_ids([child])[child]
        assert ref.pdf_role == "supplement"
        assert (
            ref.title == "Supporting Information: State of the art in nitrate reduction"
        )
        assert ref.year == 2024
        si = ref.meta["si_parent"]
        assert si["ref_id"] == parent and si["source"] == "manual"
        assert si["declared_at"].endswith("Z")
        with store.pool.connection() as conn:
            assert supplement_parent(conn, child) == (parent, "parent2024main")
            rel = conn.execute(
                "SELECT relation, meta->>'role' FROM links WHERE src_ref_id=%s",
                (child,),
            ).fetchone()
        assert rel == (SI_RELATION, "supplement")

    def test_supplement_of_accepts_pa_handle_and_keeps_si_title(
        self, store: Store, handler: PaperHandler
    ) -> None:
        parent = _seed_paper(store, slug="parent2024main")
        child = _seed_paper(
            store, slug="stray2024si", title="Supporting Information: Custom", doi=""
        )
        handler.edit(id=child, supplement_of=f"pa{parent}")
        ref = store.fetch_refs_by_ids([child])[child]
        assert ref.title == "Supporting Information: Custom"
        assert ref.year == 2020  # child's own year kept

    def test_supplement_of_refusals(self, store: Store, handler: PaperHandler) -> None:
        parent = _seed_paper(store, slug="parent2024main")
        child = _seed_paper(store, slug="stray2024si", doi="")
        with_doi = _seed_paper(store, slug="hasdoi2024x", doi="10.9/own")
        with pytest.raises(BadInput, match="no such live paper"):
            handler.edit(id=child, supplement_of="nonesuch1999")
        with pytest.raises(BadInput, match="itself"):
            handler.edit(id=child, supplement_of="stray2024si")
        with pytest.raises(BadInput, match="DOI of its own") as exc:
            handler.edit(id=with_doi, supplement_of="parent2024main")
        assert exc.value.next
        with pytest.raises(BadInput, match="cannot be combined"):
            handler.edit(id=child, supplement_of="parent2024main", year=2000)
        handler.edit(id=child, supplement_of="parent2024main")
        # the declared SI cannot be a parent, nor re-declared
        other = _seed_paper(store, slug="other2024si", doi="")
        with pytest.raises(BadInput, match="itself a supplement"):
            handler.edit(id=other, supplement_of="stray2024si")
        with pytest.raises(BadInput, match="already the supplement of parent2024main"):
            handler.edit(id=child, supplement_of=f"pa{parent}")

    def test_edit_unknown_id_raises_notfound(
        self, store: Store, handler: PaperHandler
    ) -> None:
        with pytest.raises(NotFound):
            handler.edit(id=9_999_999, year=2020)

    def test_edit_through_runtime_dispatch_like_web(
        self, runtime_with_store: PrecisRuntime
    ) -> None:
        """End-to-end: the web posts a flat ``{kind, id, year, authors,
        …}`` payload to ``edit`` via the in-process runtime. Verify it
        reaches the handler and persists (the fake-runtime web test only
        checks forwarding, not that the verb is actually accepted)."""
        store = runtime_with_store.store
        assert store is not None
        ref_id = _seed_paper(store, slug="wang2020state", year=2020)
        body, is_error = runtime_with_store.dispatch_with_status(
            "edit",
            {
                "kind": "paper",
                "id": ref_id,
                "year": 2022,
                "authors": ["Smith, Jane", "Jones, Bob"],
            },
        )
        assert not is_error, body
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.year == 2022
        assert ref.authors == [
            {"given": "Jane", "family": "Smith"},
            {"given": "Bob", "family": "Jones"},
        ]

    def test_edit_persists_journal_and_entry_type(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``journal`` / ``entry_type`` (paper-meta-surfacing) merge into
        ``meta`` like ``abstract`` — no ``authors_source``-style
        provenance stamp (that key is authors-only; see
        ``paper_meta_enrich.py``)."""
        ref_id = _seed_paper(store, slug="wang2020state", journal="Old Journal")
        handler.edit(id=ref_id, journal="New Journal", entry_type="proceedings-article")
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.meta["journal"] == "New Journal"
        assert ref.meta["entry_type"] == "proceedings-article"
        assert "authors_source" not in ref.meta

    def test_edit_authors_bracketed_orcid_writes_human_row_and_verifies(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The web-textarea grammar's bracketed ORCID iD is parsed off
        onto the row, the write is ``source='human'`` (docs/backlog
        precis.utils.authors module docstring), and — since an author byline was
        passed — the paper's ``human_verified_at`` sign-off stamp is
        also set (once, not doubled by any other write on this path)."""
        ref_id = _seed_paper(store, slug="luo2024ronggang")
        handler.edit(id=ref_id, authors=["Luo, Ronggang [0000-0002-1825-0097]"])
        rows = store.get_paper_authors(ref_id)
        assert len(rows) == 1
        assert rows[0]["orcid"] == "0000-0002-1825-0097"
        assert rows[0]["source"] == "human"
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.human_verified_at is not None

    def test_edit_author_case_preserves_unchanged_coauthor_row(
        self, store: Store, handler: PaperHandler
    ) -> None:
        orcid = "0000-0002-1825-0097"
        person = store.insert_ref(
            kind="orcid", slug=f"orcid:{orcid}", title="Bryan R. Goldsmith"
        )
        ref_id = _seed_paper(store, slug="tian2024")
        store.set_paper_authors(
            ref_id,
            [
                "ying tian",
                {
                    "given": "Bryan R.",
                    "family": "Goldsmith",
                    "orcid": orcid,
                    "openalex_author_id": "A123",
                },
            ],
            source="openalex",
        )
        store.verify_paper_author(ref_id, 2, source="orcid")
        before = store.get_paper_authors(ref_id)[1]
        assert before["person_ref_id"] == person.id
        assert before["verified_at"] is not None

        authors = ["Tian, Ying", f"Goldsmith, Bryan R. [{orcid}]"]
        handler.edit(id=ref_id, authors=authors)
        rows = store.get_paper_authors(ref_id)
        assert rows[0]["given"] == "Ying"
        assert rows[0]["family"] == "Tian"
        assert rows[0]["source"] == "human"
        assert rows[1] == before
        assert store.fetch_refs_by_ids([ref_id])[ref_id].authors == [
            {"given": "Ying", "family": "Tian"},
            {
                "given": "Bryan R.",
                "family": "Goldsmith",
                "orcid": orcid,
                "openalex_author_id": "A123",
            },
        ]

        handler.edit(id=ref_id, authors=authors)
        assert store.get_paper_authors(ref_id) == rows

    def test_edit_dry_run_previews_journal_and_entry_type(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref_id = _seed_paper(store, slug="wang2020state", journal="Old Journal")
        resp = handler.edit(
            id=ref_id,
            journal="New Journal",
            entry_type="book-chapter",
            dry_run=True,
        )
        assert "journal: 'Old Journal' → 'New Journal'" in resp.body
        assert "entry_type: '(none)' → 'book-chapter'" in resp.body
        # Dry run writes nothing.
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.meta["journal"] == "Old Journal"
        assert "entry_type" not in ref.meta

    def test_edit_persists_locator_fields(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr515469: ``volume`` / ``issue`` / ``pages`` / ``url`` merge
        into ``meta`` under the keys the exporters read — Crossref
        ``issue`` lands as ``meta.number`` (the enricher's spelling)."""
        ref_id = _seed_paper(store, slug="zemel1993hintons")
        handler.edit(
            id=ref_id,
            volume="7",
            issue="3",
            pages="549-564",
            url="https://example.org/paper",
        )
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.meta["volume"] == "7"
        assert ref.meta["number"] == "3"
        assert ref.meta["pages"] == "549-564"
        assert ref.meta["url"] == "https://example.org/paper"

    def test_edit_locator_fields_reach_bibtex(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The BibTeX view emits the locator fields an edit just wrote —
        the workaround (volume/pages stuffed into ``journal=``) is gone."""
        ref_id = _seed_paper(store, slug="zemel1993hintonb")
        handler.edit(id=ref_id, volume="7", issue="3", pages="549-564")
        bib = handler.get(id=ref_id, view="bibtex").body
        assert "volume = {7}" in bib
        assert "number = {3}" in bib
        assert "pages = {549-564}" in bib

    def test_edit_entry_type_validated_and_lowercased(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """``entry_type=`` is checked against the Crossref vocabulary
        (stored lowercase, matching what the enricher writes); an
        unknown value is refused with the accepted list."""
        ref_id = _seed_paper(store, slug="wang2020et")
        with pytest.raises(BadInput, match="not a Crossref type"):
            handler.edit(id=ref_id, entry_type="magazine-piece")
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert "entry_type" not in ref.meta
        handler.edit(id=ref_id, entry_type="Proceedings-Article")
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.meta["entry_type"] == "proceedings-article"
        # The series/component Crossref types are accepted too (Opus
        # review of gr515478 — they were the two vocab gaps left).
        for et in ("proceedings-series", "report-component"):
            handler.edit(id=ref_id, entry_type=et)
            ref = store.fetch_refs_by_ids([ref_id])[ref_id]
            assert ref.meta["entry_type"] == et

    def test_edit_locator_scalar_values_coerce(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A numeric locator (``args={'volume': 12}`` flattened to
        ``volume=12``) coerces to str instead of dropping silently; a
        compound value is refused with a named error."""
        ref_id = _seed_paper(store, slug="zemel1993hintonc")
        handler.edit(id=ref_id, volume=12)
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert ref.meta["volume"] == "12"
        junk: Any = ["7"]
        with pytest.raises(BadInput, match="takes a string or a number"):
            handler.edit(id=ref_id, volume=junk)
        assert ref.meta["volume"] == "12"

    def test_edit_persists_chapter_fields(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr725252: ``booktitle=`` / ``editors=`` / ``publisher=`` merge
        into the meta keys the exporters read (``container_title`` /
        ``editors`` / ``publisher``) — a chapter record can carry its
        book. ``editors=`` takes the same shapes as ``authors=`` and is
        canonicalised the same way."""
        ref_id = _seed_paper(store, slug="baowan2009ch")
        handler.edit(
            id=ref_id,
            booktitle="IUTAM Symposium on Modelling Nanomaterials and Nanosystems",
            editors=["Wang, Baowan", {"given": "J. A.", "family": "Smith"}],
            publisher="Springer",
        )
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert (
            ref.meta["container_title"]
            == "IUTAM Symposium on Modelling Nanomaterials and Nanosystems"
        )
        assert ref.meta["editors"] == [
            {"given": "Baowan", "family": "Wang"},
            {"given": "J. A.", "family": "Smith"},
        ]
        assert ref.meta["publisher"] == "Springer"

    def test_edit_chapter_fields_reach_bibtex(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """The bibtex view prints the chapter fields an edit just wrote."""
        ref_id = _seed_paper(store, slug="baowan2009bib")
        handler.edit(
            id=ref_id,
            entry_type="book-chapter",
            booktitle="IUTAM Symposium on Modelling Nanomaterials and Nanosystems",
            editors=["Wang, Baowan"],
            publisher="Springer",
            pages="1-10",
        )
        bib = handler.get(id=ref_id, view="bibtex").body
        assert (
            "booktitle = {IUTAM Symposium on Modelling Nanomaterials and Nanosystems}"
            in bib
        )
        assert "editor = {Wang, Baowan}" in bib
        assert "publisher = {Springer}" in bib

    def test_edit_dry_run_previews_chapter_fields(
        self, store: Store, handler: PaperHandler
    ) -> None:
        ref_id = _seed_paper(store, slug="baowan2009dry")
        resp = handler.edit(
            id=ref_id,
            booktitle="IUTAM Symposium on Modelling Nanomaterials and Nanosystems",
            editors=["Wang, Baowan"],
            publisher="Springer",
            dry_run=True,
        )
        assert (
            "booktitle: '(none)' → 'IUTAM Symposium on Modelling "
            "Nanomaterials and Nanosystems'" in resp.body
        )
        assert "editors: 0 → 1" in resp.body
        assert "publisher: '(none)' → 'Springer'" in resp.body
        # Dry run writes nothing.
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert "container_title" not in ref.meta

    def test_edit_editors_blank_or_junk_refused(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """gr548255's blank-is-keep rule extends to ``editors=``; an
        all-junk list is refused like ``authors=``."""
        ref_id = _seed_paper(store, slug="baowan2009blank")
        with pytest.raises(BadInput, match="editors=<empty>"):
            handler.edit(id=ref_id, editors=[])
        with pytest.raises(BadInput, match="no usable editor names"):
            handler.edit(id=ref_id, editors=["this is not a name at all ok"])
        ref = store.fetch_refs_by_ids([ref_id])[ref_id]
        assert "editors" not in ref.meta


# ---------------------------------------------------------------------------
# edit() — DOI-edit metadata-clobber guard (gr180189)
# ---------------------------------------------------------------------------


def _doi_edit_events(store: Store, ref_id: int) -> list[dict[str, Any]]:
    with store.pool.connection() as conn:
        rows = conn.execute(
            "SELECT payload FROM ref_events "
            "WHERE ref_id = %s AND event = 'doi_edit_metadata_risk' "
            "ORDER BY event_id",
            (ref_id,),
        ).fetchall()
    return [r[0] for r in rows]


class TestPaperEditDoiWarning:
    """A DOI edit never overwrites title/authors itself, but the
    *next* metadata re-resolve pass trusts whatever DOI is on file — a
    wrong DOI edit is exactly how gr180189 corrupted pa1056. The guard
    warns (in the response body and a ``doi_edit_metadata_risk``
    ref_event); it never blocks the edit."""

    def test_doi_change_warns_generically_without_crossref(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Crossref unreachable/miss → the cheap, no-fetch note still
        fires (a paper with an existing title is at risk regardless of
        whether we can verify the new DOI right now)."""
        import precis.ingest.crossref as crossref_mod

        monkeypatch.setattr(crossref_mod, "lookup_crossref", lambda *a, **k: None)
        ref_id = _seed_paper(
            store, slug="wang2020state", doi="10.1/old", title="Original Title"
        )
        resp = handler.edit(id=ref_id, doi="10.2/new")
        assert "note: doi changed to '10.2/new'" in resp.body
        assert "WARNING" not in resp.body
        events = _doi_edit_events(store, ref_id)
        assert len(events) == 1
        assert events[0]["doi"] == "10.2/new"
        assert events[0]["title"] == "Original Title"
        assert "crossref_title" not in events[0]

    def test_doi_change_no_warning_without_existing_title(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """A bare stub (no title yet) has nothing for a re-resolve to
        clobber — no warning, no event."""
        ref = store.insert_ref(kind="paper", slug="notitle2020", title="")
        store.set_ref_identifier(ref.id, "doi", "10.1/old", source="edit")
        resp = handler.edit(id=ref.id, doi="10.2/new")
        assert "note:" not in resp.body
        assert "WARNING" not in resp.body
        assert _doi_edit_events(store, ref.id) == []

    def test_doi_change_no_warning_when_doi_unchanged(
        self, store: Store, handler: PaperHandler
    ) -> None:
        """Editing something else entirely (no ``doi=``) never trips
        the guard."""
        ref_id = _seed_paper(store, slug="wang2020state", doi="10.1/old", year=2020)
        resp = handler.edit(id=ref_id, year=2021)
        assert "note:" not in resp.body
        assert _doi_edit_events(store, ref_id) == []

    def test_doi_change_escalates_on_crossref_title_mismatch(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The new DOI resolves to an unrelated title on Crossref — the
        gr180189 signature — so the warning escalates and the event
        records the mismatch score."""
        import precis.ingest.crossref as crossref_mod

        monkeypatch.setattr(
            crossref_mod,
            "lookup_crossref",
            lambda *a, **k: {
                "title": "A Completely Unrelated Study on Zebrafish Genetics"
            },
        )
        ref_id = _seed_paper(
            store,
            slug="wang2020state",
            doi="10.1/old",
            title="State of the art in nitrate reduction",
        )
        resp = handler.edit(id=ref_id, doi="10.2/new")
        assert "WARNING: doi '10.2/new'" in resp.body
        assert "different paper" in resp.body
        events = _doi_edit_events(store, ref_id)
        assert len(events) == 1
        assert events[0]["crossref_title"] == (
            "A Completely Unrelated Study on Zebrafish Genetics"
        )
        assert events[0]["title_score"] < 0.6

    def test_doi_change_stays_generic_on_crossref_title_match(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The new DOI's Crossref title agrees with the stored title —
        no escalation, just the generic note."""
        import precis.ingest.crossref as crossref_mod

        monkeypatch.setattr(
            crossref_mod,
            "lookup_crossref",
            lambda *a, **k: {"title": "State of the art in nitrate reduction"},
        )
        ref_id = _seed_paper(
            store,
            slug="wang2020state",
            doi="10.1/old",
            title="State of the art in nitrate reduction",
        )
        resp = handler.edit(id=ref_id, doi="10.2/new")
        assert "note: doi changed" in resp.body
        assert "WARNING" not in resp.body
        events = _doi_edit_events(store, ref_id)
        assert events[0]["title_score"] >= 0.6

    def test_doi_change_never_blocks_on_crossref_failure(
        self, store: Store, handler: PaperHandler, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Crossref lookup that raises is swallowed — the edit still
        succeeds with the generic note, never a 5xx / raised error."""
        import precis.ingest.crossref as crossref_mod

        def _boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("network is down")

        monkeypatch.setattr(crossref_mod, "lookup_crossref", _boom)
        ref_id = _seed_paper(
            store, slug="wang2020state", doi="10.1/old", title="Original Title"
        )
        resp = handler.edit(id=ref_id, doi="10.2/new")
        assert "note: doi changed" in resp.body
        ids = store.identifiers_for_refs([ref_id])[ref_id]
        assert ids["doi"] == "10.2/new"  # the edit itself still landed


# ---------------------------------------------------------------------------
# next= hints on refusals (M3 / gr494831 burn-down)
# ---------------------------------------------------------------------------


def test_put_tags_on_existing_paper_names_tag_call(
    store: Store, handler: PaperHandler
) -> None:
    """``tags=`` with a pdf_url/mode action refuses with next= naming tag()."""
    _seed_paper(store)
    with pytest.raises(BadInput, match="tags= applies only") as exc:
        handler.put(
            id="wang2020state",
            tags=["t"],
            args={"pdf_url": "https://example.org/x.pdf"},
        )
    assert exc.value.next is not None
    assert 'create {"path": "paper/tag"' in str(exc.value.next)
