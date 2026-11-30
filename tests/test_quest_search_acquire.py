"""Tests for the ACQUIRING quest lit-search (``precis.quest.search``).

Covers the two new primitives:

* :func:`precis.ingest.semantic_scholar.search_s2_papers` — a multi-result S2
  free-text search, degrading to ``[]`` on any error.
* :func:`precis.quest.search.make_acquiring_search` — a ``search_fn`` that
  layers S2 + ``PaperHandler.acquire`` on top of the held-corpus lexical
  default, swallowing per-candidate acquire failures.

No DB is touched: ``search_refs_lexical`` and ``PaperHandler.acquire`` are
both stubbed, matching the style of ``tests/test_quest_tick_job.py``.
"""

from __future__ import annotations

import inspect
import sys
from types import SimpleNamespace
from typing import Any, cast

import pytest

from precis.ingest import semantic_scholar as s2mod
from precis.quest import search as qsearch
from tests._fakes import FakeStore as _FakeStoreBase


@pytest.fixture(autouse=True)
def _clear_s2_cache() -> None:
    s2mod._cache.clear()


# ── search_s2_papers ─────────────────────────────────────────────────


class _FakeItems:
    def __init__(self, items: list[Any]) -> None:
        self.items = items


class _FakePaper:
    def __init__(self, doi: str | None, title: str = "a paper") -> None:
        self.title = title
        self.authors: list[Any] = []
        self.year = 2024
        self.externalIds = {"DOI": doi} if doi else {}
        self.paperId = "abc123"
        self.venue = ""
        self.abstract = ""


class TestSearchS2Papers:
    def test_returns_list_of_dicts_with_doi(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_results = _FakeItems(
            [_FakePaper("10.1/one"), _FakePaper("10.1/two"), _FakePaper(None)]
        )
        monkeypatch.setattr(
            s2mod, "_search_fast_fail", lambda sch, q, limit: fake_results
        )
        out = s2mod.search_s2_papers("query text", limit=3)
        assert len(out) == 3
        assert out[0]["doi"] == "10.1/one"
        assert out[1]["doi"] == "10.1/two"
        assert out[2]["doi"] is None

    def test_respects_limit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake_results = _FakeItems([_FakePaper(f"10.1/{i}") for i in range(5)])
        monkeypatch.setattr(
            s2mod, "_search_fast_fail", lambda sch, q, limit: fake_results
        )
        out = s2mod.search_s2_papers("query text", limit=2)
        assert len(out) == 2

    def test_empty_results_returns_empty_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            s2mod, "_search_fast_fail", lambda sch, q, limit: _FakeItems([])
        )
        assert s2mod.search_s2_papers("query text") == []

    def test_none_results_returns_empty_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(s2mod, "_search_fast_fail", lambda sch, q, limit: None)
        assert s2mod.search_s2_papers("query text") == []

    def test_exception_degrades_to_empty_list(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(sch: Any, q: str, limit: int) -> Any:
            raise RuntimeError("network down")

        monkeypatch.setattr(s2mod, "_search_fast_fail", _boom)
        assert s2mod.search_s2_papers("query text") == []


# ── make_acquiring_search ────────────────────────────────────────────


class _Row:
    def __init__(self, id_: int, kind: str = "paper") -> None:
        self.id = id_
        self.kind = kind


class FakeStore(_FakeStoreBase):
    """Minimal store stub: the local leg's ``search_chunks_across_kinds`` and
    the quest-draft exclusion's ``links_for`` are what is exercised.

    ``held`` is a list of ref ids (papers) or ``(id, kind)`` pairs."""

    def __init__(self, held_ids: list[Any]) -> None:
        super().__init__()
        self._held = [h if isinstance(h, tuple) else (h, "paper") for h in held_ids]
        self.local_calls: list[dict[str, Any]] = []

    def search_chunks_across_kinds(self, **kw: Any) -> list[tuple[Any, _Row, float]]:
        self.local_calls.append(kw)
        return [(None, _Row(i, k), 1.0) for i, k in self._held]

    def links_for(self, *a: Any, **kw: Any) -> list[Any]:
        return []


class _FakeResponse:
    def __init__(self, body: str, ref_id: int | None = None) -> None:
        self.body = body
        self.ref_id = ref_id


def _fake_hub() -> Any:
    # PaperHandler.__init__ only touches hub.store / hub.embedder.
    return SimpleNamespace(store=object(), embedder=None)


class TestMakeAcquiringSearch:
    def test_returns_callable_with_search_fn_arity(self) -> None:
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        assert callable(fn)
        params = list(inspect.signature(fn).parameters)
        assert params == ["store", "query", "exclude_ref_ids"]

    def test_held_plus_acquired_deduped_and_excluded(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            s2mod,
            "search_s2_papers",
            lambda query, limit: [
                {"doi": "10.1/aaa", "title": "paper a"},
                {"doi": "10.1/bbb", "title": "paper b"},
            ],
        )

        calls: list[dict[str, Any]] = []

        def _fake_acquire(self: Any, **kw: Any) -> _FakeResponse:
            calls.append(kw)
            n = 901 if kw["identifier"] == "doi:10.1/aaa" else 902
            return _FakeResponse(
                body=f"acquire: minted stub paper id=pa{n} (…)", ref_id=n
            )

        monkeypatch.setattr("precis.handlers.paper.PaperHandler.acquire", _fake_acquire)

        fn = qsearch.make_acquiring_search(164903, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11])
        out = fn(store, "NO NH3 Pd catalyst", [])

        # held-corpus hits carry their ts_rank_cd score; S2-acquired
        # candidates carry score=None (no relevance signal of their own —
        # see make_acquiring_search's docstring).
        assert out == [(10, 1.0), (11, 1.0), (901, None), (902, None)]
        assert len(calls) == 2
        # No context_ref_id: acquire() must not link related-to->quest here
        # unconditionally (quest-tick-incident-fix.md item 5) — only
        # run_search_step's floor+MAX_LINK_PER_QUERY-bounded serves link may
        # associate an acquired paper with the quest.
        assert "context_ref_id" not in calls[0]
        assert "quest lit-search" in calls[0]["reason"]

    def test_exclude_ref_ids_removed_from_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            s2mod,
            "search_s2_papers",
            lambda query, limit: [{"doi": "10.1/aaa", "title": "paper a"}],
        )
        monkeypatch.setattr(
            "precis.handlers.paper.PaperHandler.acquire",
            lambda self, **kw: _FakeResponse(
                body="acquire: minted stub paper id=901", ref_id=901
            ),
        )

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11])
        out = fn(store, "q", [11, 901])

        assert out == [(10, 1.0)]

    def test_acquired_id_is_ref_id_not_ack_wording(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr690594: the acquired paper id is ``Response.ref_id``; an ack
        whose prose carries no ``id=N`` still counts as acquired."""
        monkeypatch.setattr(
            s2mod,
            "search_s2_papers",
            lambda query, limit: [{"doi": "10.1/aaa", "title": "paper a"}],
        )
        monkeypatch.setattr(
            "precis.handlers.paper.PaperHandler.acquire",
            lambda self, **kw: _FakeResponse(
                body="acquire: minted stub paper pa901", ref_id=901
            ),
        )

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10])
        assert fn(store, "q", []) == [(10, 1.0), (901, None)]

    def test_acquire_exception_is_swallowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            s2mod,
            "search_s2_papers",
            lambda query, limit: [
                {"doi": "10.1/bad", "title": "bad paper"},
                {"doi": "10.1/good", "title": "good paper"},
            ],
        )

        def _fake_acquire(self: Any, **kw: Any) -> _FakeResponse:
            if kw["identifier"] == "doi:10.1/bad":
                raise RuntimeError("resolver timed out")
            return _FakeResponse(body="acquire: minted stub paper id=902", ref_id=902)

        monkeypatch.setattr("precis.handlers.paper.PaperHandler.acquire", _fake_acquire)

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10])
        out = fn(store, "q", [])

        assert out == [(10, 1.0), (902, None)]

    def test_s2_search_exception_still_returns_held(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(query: str, limit: int) -> Any:
            raise RuntimeError("s2 down")

        monkeypatch.setattr(s2mod, "search_s2_papers", _boom)

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11])
        out = fn(store, "q", [])

        assert out == [(10, 1.0), (11, 1.0)]

    def test_no_doi_candidates_are_skipped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            s2mod,
            "search_s2_papers",
            lambda query, limit: [{"doi": None, "title": "no doi"}],
        )
        calls: list[dict[str, Any]] = []

        def _rec_acquire(self: Any, **kw: Any) -> _FakeResponse:
            calls.append(kw)
            return _FakeResponse(body="id=999", ref_id=999)

        monkeypatch.setattr("precis.handlers.paper.PaperHandler.acquire", _rec_acquire)

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[])
        out = fn(store, "q", [])

        assert out == []
        assert calls == []


# ── HyDE searches payload (dossier-hygiene design) ──────────────────────


class TestParseSearchEntry:
    """:func:`precis.quest.search._parse_search_entry` — accepts either the
    legacy plain query string, or ``{"query": ..., "hypothetical": ...}``."""

    def test_plain_string_shape(self) -> None:
        entry = qsearch._parse_search_entry("  photocatalytic nitrate reduction  ")
        assert entry == qsearch.SearchQuery(
            query="photocatalytic nitrate reduction", hypothetical=None
        )

    def test_dict_shape_with_hypothetical(self) -> None:
        entry = qsearch._parse_search_entry(
            {
                "query": "rate limiting step",
                "hypothetical": "The rate-limiting step is proton transfer.",
            }
        )
        assert entry == qsearch.SearchQuery(
            query="rate limiting step",
            hypothetical="The rate-limiting step is proton transfer.",
        )

    def test_dict_shape_without_hypothetical(self) -> None:
        entry = qsearch._parse_search_entry({"query": "a query"})
        assert entry == qsearch.SearchQuery(query="a query", hypothetical=None)

    def test_blank_query_in_dict_is_none(self) -> None:
        assert qsearch._parse_search_entry({"query": "   "}) is None
        assert qsearch._parse_search_entry({"hypothetical": "no query given"}) is None

    def test_blank_string_is_none(self) -> None:
        assert qsearch._parse_search_entry("   ") is None
        assert qsearch._parse_search_entry(None) is None

    def test_blank_hypothetical_normalizes_to_none(self) -> None:
        entry = qsearch._parse_search_entry({"query": "q", "hypothetical": "   "})
        assert entry is not None
        assert entry.hypothetical is None


class TestHydeCorpusHits:
    """:func:`precis.quest.search._hyde_corpus_hits` — the corpus leg that
    fuses ``query``/``hypothetical`` via
    :class:`precis.handlers._paper_search.FusedBlockSearch` instead of
    plain lexical (dossier-hygiene design). The fusion call itself is
    mocked — this is a routing test, not an integration test of broad
    retrieval."""

    def test_routes_query_and_hypothetical_as_queries_and_answers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.handlers._paper_search import FusedBlockSearch

        calls: list[dict[str, Any]] = []

        def _fake_run(self: Any, **kw: Any) -> Any:
            calls.append(kw)
            return SimpleNamespace(
                hits=[
                    (None, SimpleNamespace(id=42), 1.0),
                    (None, SimpleNamespace(id=7), 0.5),
                ]
            )

        monkeypatch.setattr(FusedBlockSearch, "run", _fake_run)

        store: Any = object()
        out = qsearch._hyde_corpus_hits(
            store,
            None,
            1,
            "rate limiting step",
            "The rate-limiting step is proton transfer to the surface oxygen.",
            [],
        )

        assert out == [(42, 1.0), (7, 0.5)]
        assert len(calls) == 1
        assert calls[0]["queries"] == ["rate limiting step"]
        assert calls[0]["answers"] == [
            "The rate-limiting step is proton transfer to the surface oxygen."
        ]
        assert calls[0]["q"] == "rate limiting step"

    def test_excludes_and_dedups(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from precis.handlers._paper_search import FusedBlockSearch

        def _fake_run(self: Any, **kw: Any) -> Any:
            return SimpleNamespace(
                hits=[
                    (None, SimpleNamespace(id=1), 1.0),
                    (None, SimpleNamespace(id=2), 0.9),
                    (None, SimpleNamespace(id=1), 0.8),  # dup ref, e.g. 2 blocks
                ]
            )

        monkeypatch.setattr(FusedBlockSearch, "run", _fake_run)

        store: Any = object()
        out = qsearch._hyde_corpus_hits(
            store, None, 1, "q", "a hypothetical passage", [2]
        )
        # 2 excluded, 1 deduped to a single entry (first-seen score kept)
        assert out == [(1, 1.0)]

    def test_degrades_to_empty_on_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from precis.handlers._paper_search import FusedBlockSearch

        def _boom(self: Any, **kw: Any) -> Any:
            raise RuntimeError("fusion blew up")

        monkeypatch.setattr(FusedBlockSearch, "run", _boom)

        store: Any = object()
        out = qsearch._hyde_corpus_hits(store, None, 1, "q", "a hypothetical", [])
        assert out == []


# ── local-first (quest-tick-local-first-search) ──────────────────────────


class _S2Stub:
    """Records S2 calls (queries and limits); optionally raises."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.limits: list[int] = []
        self.raises = raises

    def __call__(self, query: str, limit: int) -> list[dict[str, Any]]:
        self.calls.append(query)
        self.limits.append(limit)
        if self.raises is not None:
            raise self.raises
        return [{"doi": "10.1/new", "title": "new"}]


def _stub_acquire(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _acq(self: Any, **kw: Any) -> _FakeResponse:
        calls.append(kw)
        return _FakeResponse(body="acquire: minted stub paper id=901", ref_id=901)

    monkeypatch.setattr("precis.handlers.paper.PaperHandler.acquire", _acq)
    return calls


class TestLocalFirst:
    def test_answered_by_held_finding_peeks_instead_of_acquiring(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """gr626691: an answered graph no longer skips outside; it runs the
        bounded peek, not the full acquire leg."""
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        acquires = _stub_acquire(monkeypatch)

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(
            held_ids=[(50, "finding"), (51, "finding"), (52, "paper")]
        )
        out = fn(store, "claim provenance", [])

        # local hits first, then the peek's acquired candidate
        assert [rid for rid, _ in out] == [50, 51, 52, 901]
        assert s2.calls == ["claim provenance"]
        assert s2.limits == [2]  # the peek bound, not the full acquire leg
        assert len(acquires) == 1
        rep = fn.report_for("claim provenance")
        assert rep is not None
        assert (rep.local, rep.acquired, rep.external_ran) == (3, 1, True)
        assert rep.peeked is True and rep.forced is False
        # the hybrid cross-kind primitive over all five kinds
        assert store.local_calls[0]["kinds"] == list(qsearch.LOCAL_KINDS)

    def test_no_local_hit_still_acquires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[])
        out = fn(store, "novel topic", [])

        assert out == [(901, None)]
        assert s2.calls == ["novel topic"]
        rep = fn.report_for("novel topic")
        assert rep is not None
        assert (rep.local, rep.acquired, rep.external_ran) == (0, 1, True)

    def test_s2_raising_keeps_local_hits_and_records_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = _S2Stub(raises=RuntimeError("429 rate limited"))
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[(50, "finding")])
        out = fn(store, "q", [])

        assert out == [(50, 1.0)]
        rep = fn.report_for("q")
        assert rep is not None
        assert rep.external_error is not None and "429" in rep.external_error

    def test_local_search_failure_degrades_to_external(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(s2mod, "search_s2_papers", _S2Stub())
        _stub_acquire(monkeypatch)

        class _Boom(FakeStore):
            def search_chunks_across_kinds(self, **kw: Any) -> Any:
                raise RuntimeError("db down")

        fn = qsearch.make_acquiring_search(1, _fake_hub())
        boom: Any = _Boom(held_ids=[])
        out = fn(boom, "q", [])
        assert out == [(901, None)]

    def test_already_linked_hits_count_toward_enough(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [10, 11])
        assert [rid for rid, _ in out] == [12, 901]
        # graph answered even though two are already linked: the peek bound
        # ran, not the thin-graph acquire leg
        assert s2.limits == [2]
        rep = fn.report_for("q")
        assert rep is not None and rep.peeked is True

    def test_floor_applies_to_enough(self, monkeypatch: pytest.MonkeyPatch) -> None:
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)
        monkeypatch.setenv("PRECIS_QUEST_SEARCH_FLOOR", "5.0")
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])  # all score 1.0 < floor
        fn(store, "q", [])
        assert s2.calls == ["q"]


class _StepStore(FakeStore):
    """Adds what ``run_search_step`` touches beyond the search itself."""

    def __init__(self, held_ids: list[Any]) -> None:
        super().__init__(held_ids)
        self.links: list[dict[str, Any]] = []

    def add_link(self, **kw: Any) -> None:
        self.links.append(kw)

    def add_tag(self, *a: Any, **kw: Any) -> None:
        return None


class TestRunSearchStepLocalFirst:
    @pytest.fixture(autouse=True)
    def _plumbing(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        monkeypatch.setattr(qsearch, "_live_servers", lambda store, qid: [])
        monkeypatch.setattr(qsearch, "quest_tag_value", lambda qid, store: f"qu{qid}")
        monkeypatch.setattr(
            qsearch, "append_entry", lambda store, qid, **kw: entries.append(kw)
        )
        self.entries = entries
        return entries

    def test_logbook_names_local_hits_and_acquisitions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(s2mod, "search_s2_papers", _S2Stub())
        _stub_acquire(monkeypatch)
        fn = qsearch.make_acquiring_search(7, _fake_hub())
        store: Any = _StepStore(held_ids=[(50, "finding")])
        step = qsearch.run_search_step(store, 7, ["thin query"], search_fn=fn)

        assert step.papers_linked == 2  # the finding + the acquired paper
        assert "local 1, acquired 1" in self.entries[0]["text"]
        assert "graph thin, outside searched" in self.entries[0]["text"]

    def test_answered_query_logbook_says_outside_peeked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)
        fn = qsearch.make_acquiring_search(7, _fake_hub())
        store: Any = _StepStore(
            held_ids=[(50, "finding"), (51, "finding"), (52, "paper"), (53, "paper")]
        )
        qsearch.run_search_step(store, 7, ["q"], search_fn=fn)

        assert "local 4, acquired 1" in self.entries[0]["text"]
        assert "graph answered, outside peeked" in self.entries[0]["text"]
        assert s2.limits == [2]
        # bounded by MAX_LINK_PER_QUERY: local hits fill it, the peeked paper
        # is acquired but not linked this step
        assert [ln["src_ref_id"] for ln in store.links] == [50, 51, 52]
        assert all(ln["relation"] == "serves" for ln in store.links)

    def test_draft_and_memory_hits_count_but_are_not_linked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)
        fn = qsearch.make_acquiring_search(7, _fake_hub())
        store: Any = _StepStore(
            held_ids=[(60, "draft"), (61, "memory"), (62, "concept"), (63, "paper")]
        )
        qsearch.run_search_step(store, 7, ["q"], search_fn=fn)

        # 4 local hits answered it: the peek bound ran, not the full leg
        assert s2.limits == [2]
        # drafts and memories are never linked; the peeked paper is
        assert [ln["src_ref_id"] for ln in store.links] == [62, 63, 901]

    def test_s2_failure_does_not_raise_and_is_logged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            s2mod, "search_s2_papers", _S2Stub(raises=RuntimeError("429"))
        )
        fn = qsearch.make_acquiring_search(7, _fake_hub())
        store: Any = _StepStore(held_ids=[(50, "finding")])
        step = qsearch.run_search_step(store, 7, ["q"], search_fn=fn)

        assert step.papers_linked == 1
        assert "outside search failed" in self.entries[0]["text"]


# ── embedder-less local leg is flagged (lexical-only) ────────────────────


class _SentinelEmbedder:
    def embed_one(self, text: str) -> list[float]:
        return [0.0]


class TestLexicalOnlyFlag:
    @pytest.fixture(autouse=True)
    def _no_s2(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(s2mod, "search_s2_papers", _S2Stub())
        _stub_acquire(monkeypatch)

    def test_no_embedder_flags_report_and_logbook_clause(self) -> None:
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[(50, "finding")])
        fn(store, "q one", [])
        rep = fn.report_for("q one")
        assert rep is not None
        assert rep.lexical_only is True
        assert "lexical-only" in qsearch._sources_clause(rep)

    def test_embedder_present_no_flag_no_marker(self) -> None:
        fn = qsearch.make_acquiring_search(1, _fake_hub(), _SentinelEmbedder())
        store: Any = FakeStore(held_ids=[(50, "finding")])
        fn(store, "q one", [])
        rep = fn.report_for("q one")
        assert rep is not None
        assert rep.lexical_only is False
        assert "lexical-only" not in qsearch._sources_clause(rep)

    def test_hub_embedder_counts(self) -> None:
        hub = SimpleNamespace(store=object(), embedder=_SentinelEmbedder())
        fn = qsearch.make_acquiring_search(1, hub)
        store: Any = FakeStore(held_ids=[])
        fn(store, "q", [])
        rep = fn.report_for("q")
        assert rep is not None and rep.lexical_only is False

    def test_warning_fires_once_per_instance(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[])
        with caplog.at_level("WARNING", logger=qsearch.log.name):
            fn(store, "first query", [])
            fn(store, "second query", [])
        hits = [r for r in caplog.records if "lexical-only" in r.getMessage()]
        assert len(hits) == 1
        assert hits[0].levelname == "WARNING"

    def test_no_warning_with_embedder(self, caplog: pytest.LogCaptureFixture) -> None:
        fn = qsearch.make_acquiring_search(1, _fake_hub(), _SentinelEmbedder())
        store: Any = FakeStore(held_ids=[])
        with caplog.at_level("WARNING", logger=qsearch.log.name):
            fn(store, "q", [])
        assert not [r for r in caplog.records if "lexical-only" in r.getMessage()]


class TestLocalGraphSearchSemantic:
    """Real store: a semantic-only match is found with an embedder, missed
    without one (websearch_to_tsquery ANDs every word)."""

    def test_semantic_match_needs_embedder(self, store: Any) -> None:
        from precis.embedder import MockEmbedder
        from precis.store import ChunkInsert

        emb = MockEmbedder(dim=store.embedding_dim())
        query = "how do alpha beta gamma delta epsilon zeta eta theta"
        quest = store.insert_ref(kind="quest", slug=None, title="q")
        finding = store.insert_ref(kind="finding", slug=None, title="f")
        # Chunk text shares no all-words match with the query, but its vector
        # is the query's vector (deterministic semantic hit).
        store.chunks.insert_chunks(
            finding.id,
            [
                ChunkInsert(
                    ord=0,
                    text="unrelated wording about quokkas",
                    embedding=emb.embed_one(query),
                )
            ],
        )
        with_emb = qsearch._local_graph_search(store, quest.id, query, emb)
        assert finding.id in [rid for rid, _k, _s in with_emb]
        assert qsearch._local_graph_search(store, quest.id, query, None) == []


# ── CLI: roadmap tick wires the embedder ────────────────────────────────


class TestRoadmapTickCliEmbedder:
    def test_live_path_passes_embedder_everywhere(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import argparse

        import precis.quest.roadmap_tick as rt
        import precis.utils.llm.router as router
        import precis.workers.job_types.quest_tick as qt
        from precis.cli import quest as cli_quest

        sentinel = _SentinelEmbedder()
        seen: dict[str, Any] = {}

        def _fake_tick(store: Any, client: Any, qid: int, **kw: Any) -> dict[str, Any]:
            seen.update(kw)
            return {"ok": False, "error": "stub"}

        monkeypatch.setattr(qt, "build_search_embedder", lambda store: sentinel)
        monkeypatch.setattr(rt, "roadmap_role", lambda store, qid: None)
        monkeypatch.setattr(rt, "role_tier", lambda role: "big")
        monkeypatch.setattr(rt, "roadmap_tick", _fake_tick)
        monkeypatch.setattr(router, "DispatchClient", lambda **kw: object())

        args = argparse.Namespace(id=7, dry_run=False, tier=None)
        cli_quest._cmd_roadmap_tick(cast(Any, SimpleNamespace()), args)

        assert seen["embedder"] is sentinel
        assert seen["search_fn"].embedder is sentinel
        assert seen["search_fn"].hub.embedder is sentinel


class TestForceExternal:
    """``force_external`` — the roadmap supply role's escalation: the FULL
    outside leg runs even when the graph already answers (the default there
    is the small peek, gr626691)."""

    def _wire(self, monkeypatch: pytest.MonkeyPatch) -> _S2Stub:
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        monkeypatch.setattr(
            "precis.handlers.paper.PaperHandler.acquire",
            lambda self, **kw: _FakeResponse(
                body="acquire: minted stub paper id=901", ref_id=901
            ),
        )
        return s2

    def test_default_peeks_when_graph_answers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = self._wire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        assert fn.force_external is False
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [])
        # local hits first, then the peek's acquired candidate
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0), (901, None)]
        assert s2.limits == [2]  # the peek bound, not the full leg's 4
        rep = fn.report_for("q")
        assert rep is not None and rep.external_ran is True
        assert rep.forced is False and rep.peeked is True
        assert "graph answered, outside peeked" in qsearch._sources_clause(rep)

    def test_forced_runs_outside_with_three_local_hits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = self._wire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub(), force_external=True)
        assert fn.force_external is True
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [])
        # local hits first, then the acquired paper
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0), (901, None)]
        assert s2.calls == ["q"]
        assert s2.limits == [4]  # escalation gets the full acquire leg
        rep = fn.report_for("q")
        assert rep is not None
        assert rep.external_ran is True and rep.forced is True
        assert rep.peeked is False
        assert rep.local == 3 and rep.acquired == 1
        assert (
            "graph answered, outside searched (escalated)"
            in qsearch._sources_clause(rep)
        )

    def test_forced_flag_is_a_live_attribute(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = self._wire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])
        fn.force_external = True
        fn(store, "a", [])
        fn.force_external = False
        fn(store, "b", [])
        # both ran outside; the flag picks the full leg or the peek per call
        assert s2.calls == ["a", "b"]
        assert s2.limits == [4, 2]
        rep_a, rep_b = fn.report_for("a"), fn.report_for("b")
        assert rep_a is not None and rep_a.forced and not rep_a.peeked
        assert rep_b is not None and rep_b.peeked and not rep_b.forced

    def test_thin_graph_is_not_labelled_escalated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = self._wire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub(), force_external=True)
        store: Any = FakeStore(held_ids=[10])
        fn(store, "q", [])
        assert s2.limits == [4]
        rep = fn.report_for("q")
        assert rep is not None and rep.external_ran and not rep.forced
        assert rep.peeked is False
        assert "graph thin, outside searched" in qsearch._sources_clause(rep)

    def test_missing_s2_client_is_recorded_not_raised(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A venv without the [paper] extra (prod CLI tick 2026-10-03): the
        # S2 import fails inside the external leg, the local hits survive.
        monkeypatch.setitem(sys.modules, "precis.ingest.semantic_scholar", None)
        fn = qsearch.make_acquiring_search(1, _fake_hub(), force_external=True)
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [])
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0)]
        rep = fn.report_for("q")
        assert rep is not None and rep.external_ran
        assert rep.external_error is not None
        assert rep.external_error.startswith(("ImportError", "ModuleNotFoundError"))
        assert "outside search failed" in qsearch._sources_clause(rep)


# ── gr626691: the answered-graph peek ────────────────────────────────────


class TestAnsweredPeek:
    """gr626691 (Reto 2026-11-11: "always peek a little, every time"): a
    query the graph answers (at least ``LOCAL_ENOUGH`` hits above the floor)
    still runs one small bounded external lookup. Its candidates meet the
    same seen/rejected exclusions as any acquired paper, and a budget of 0
    restores the skip."""

    def test_answered_query_runs_one_bounded_external_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        acquires = _stub_acquire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        held = [10, 11, 12]
        assert len(held) >= qsearch.LOCAL_ENOUGH
        store: Any = FakeStore(held_ids=held)
        out = fn(store, "q", [])

        assert s2.calls == ["q"]  # one lookup, not zero
        # the peek budget (default 2), smaller than the full acquire leg
        assert s2.limits == [2]
        assert s2.limits[0] < qsearch._acquire_per_query()
        assert len(acquires) <= s2.limits[0]
        # local hits first, then the peek's candidate
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0), (901, None)]
        rep = fn.report_for("q")
        assert rep is not None
        assert (rep.local, rep.acquired, rep.external_ran) == (3, 1, True)
        assert rep.peeked is True and rep.forced is False  # not the escalation
        assert "graph answered, outside peeked" in qsearch._sources_clause(rep)

    def test_peek_obeys_its_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PRECIS_QUEST_PEEK_PER_QUERY", "1")
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])
        fn(store, "q", [])
        assert s2.limits == [1]

    def test_zero_budget_restores_the_skip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PRECIS_QUEST_PEEK_PER_QUERY", "0")
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        acquires = _stub_acquire(monkeypatch)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [])
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0)]
        assert s2.calls == [] and acquires == []
        rep = fn.report_for("q")
        assert rep is not None and rep.external_ran is False
        assert "outside skipped" in qsearch._sources_clause(rep)

    def test_peek_candidate_the_caller_excluded_is_dropped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``run_search_step`` passes the quest's existing servers and its
        judged-out sources as ``exclude_ref_ids``; a peeked id among them is
        dropped like any other leg's hit."""
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)  # every acquire acks id=901
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [901])
        assert s2.calls == ["q"]  # the peek ran; its candidate was held out
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0)]

    def test_peek_s2_failure_keeps_local_hits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2 = _S2Stub(raises=RuntimeError("429"))
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [])
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0)]
        rep = fn.report_for("q")
        assert rep is not None and rep.peeked and "429" in (rep.external_error or "")
        assert "outside search failed" in qsearch._sources_clause(rep)

    def test_peek_setup_failure_keeps_local_hits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The peek must never fail a search the local hits answered: a
        paper handler that cannot be constructed is recorded on the report
        like an S2 failure, and the local hits are returned."""
        monkeypatch.setattr(s2mod, "search_s2_papers", _S2Stub())

        def _boom(self: Any, **kw: Any) -> None:
            raise RuntimeError("no paper handler")

        monkeypatch.setattr("precis.handlers.paper.PaperHandler.__init__", _boom)
        fn = qsearch.make_acquiring_search(1, _fake_hub())
        store: Any = FakeStore(held_ids=[10, 11, 12])
        out = fn(store, "q", [])
        assert out == [(10, 1.0), (11, 1.0), (12, 1.0)]
        rep = fn.report_for("q")
        assert rep is not None and rep.peeked and rep.acquired == 0
        assert rep.external_error == "RuntimeError: no paper handler"
        assert "outside search failed: RuntimeError" in qsearch._sources_clause(rep)


class TestAnsweredPeekThroughTheStep:
    """The peek's candidates are ordinary candidates in
    :func:`run_search_step`: linked under the same cap, and never linked
    when the quest already has them (seen) or judged them not useful
    (rejected)."""

    #: Four local hits answer the query; only the paper is linkable, which
    #: leaves room under ``MAX_LINK_PER_QUERY`` for the peeked paper.
    HELD: list[Any] = [(60, "draft"), (61, "memory"), (62, "draft"), (63, "paper")]

    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        servers: list[Any] | None = None,
        rejected: frozenset[int] = frozenset(),
    ) -> tuple[_S2Stub, Any, qsearch.SearchStep]:
        monkeypatch.setattr(qsearch, "_live_servers", lambda store, qid: servers or [])
        monkeypatch.setattr(qsearch, "quest_tag_value", lambda qid, store: f"qu{qid}")
        monkeypatch.setattr(qsearch, "append_entry", lambda store, qid, **kw: None)
        monkeypatch.setattr(qsearch, "judged_out", lambda store, qid: rejected)
        s2 = _S2Stub()
        monkeypatch.setattr(s2mod, "search_s2_papers", s2)
        _stub_acquire(monkeypatch)  # every acquire acks id=901
        fn = qsearch.make_acquiring_search(7, _fake_hub())
        store: Any = _StepStore(held_ids=self.HELD)
        step = qsearch.run_search_step(store, 7, ["q"], search_fn=fn)
        return s2, store, step

    def test_peeked_paper_links_like_any_acquired_paper(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2, store, step = self._run(monkeypatch)
        assert s2.calls == ["q"]
        assert [ln["src_ref_id"] for ln in store.links] == [63, 901]
        assert step.papers_linked == 2

    def test_seen_peek_candidate_is_not_relinked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2, store, _step = self._run(
            monkeypatch, servers=[SimpleNamespace(id=901, kind="paper")]
        )
        assert s2.calls == ["q"]
        assert [ln["src_ref_id"] for ln in store.links] == [63]

    def test_rejected_peek_candidate_is_not_linked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        s2, store, step = self._run(monkeypatch, rejected=frozenset({901}))
        assert s2.calls == ["q"]
        assert [ln["src_ref_id"] for ln in store.links] == [63]
        assert any("considered-not-useful" in n for n in step.notes)


# ── gr592951 slice 1: a metadata-less hit is never linked ────────────────


def test_metadata_less_hit_is_not_linked(store: Any) -> None:
    """A candidate with neither title nor abstract is never linked: the
    lit-search line names the handle + reason, and a titled sibling on the
    same query still links. Real store (PG) so the serves edge and the
    logbook line are the real rows."""
    quest = store.insert_ref(kind="quest", slug=None, title="the striving").id
    bare = store.insert_ref(kind="paper", slug="meta-less", title="").id
    titled = store.insert_ref(kind="paper", slug="titled-one", title="A title").id

    qsearch.run_search_step(
        store,
        quest,
        ["surface chemistry"],
        search_fn=lambda _s, _q, _ex: [(bare, 1.0), (titled, 0.9)],
    )

    serving = {
        ln.src_ref_id
        for ln in store.links_for(quest, direction="in", relation="serves")
    }
    assert titled in serving
    assert bare not in serving
    log = " ".join(
        b.text
        for b in store.chunks.list_chunks_for_ref(quest)
        if b.chunk_kind == "quest_log"
    )
    assert f"[pa{bare}] (no title/abstract)" in log
    # Cheap triage is not a judgment: no considered verdict was written.
    assert store.links_for(quest, direction="out", relation="considered") == []


def test_link_meta_carries_query(store: Any) -> None:
    """gr592952 slice 1: the serves edge minted by a lit-search carries
    ``meta.found_by`` — the query text that surfaced the candidate — so
    the view='literature' arrival listing can name the finding query
    without parsing the logbook."""
    quest = store.insert_ref(kind="quest", slug=None, title="the striving").id
    paper = store.insert_ref(kind="paper", slug="found-one", title="A title").id

    qsearch.run_search_step(
        store,
        quest,
        ["perovskite water splitting"],
        search_fn=lambda _s, _q, _ex: [(paper, 0.9)],
    )

    edges = store.links_for(quest, direction="in", relation="serves")
    assert [ln.src_ref_id for ln in edges] == [paper]
    assert edges[0].meta.get("found_by") == "perovskite water splitting"
