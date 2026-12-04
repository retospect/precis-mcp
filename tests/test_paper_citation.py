"""Citation string -> DOI candidates (gr437652). No network: fetch is injected."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from precis.dispatch import Hub
from precis.handlers import paper
from precis.handlers.paper import PaperHandler
from precis.ingest import crossref
from precis.ingest import crossref_citation as cc
from precis.response import Response
from precis.store import Store


def _item(
    doi: str, vol: str, page: str, year: int, jt: str = "Physical Review B"
) -> dict[str, Any]:
    return {
        "DOI": doi,
        "title": ["A title"],
        "container-title": [jt],
        "volume": vol,
        "page": page,
        "issued": {"date-parts": [[year]]},
        "author": [{"family": "Kresse"}],
        "score": 50.0,
    }


def test_parse_citation() -> None:
    p = cc.parse_citation("Phys. Rev. B 47, 558 (1993)")
    assert p["year"] == "1993"
    assert p["volume"] == "47"
    assert p["page"] == "558"
    assert p["journal"].startswith("Phys. Rev. B")


def test_unambiguous_hit_has_full_confidence() -> None:
    items = [
        _item("10.1103/PhysRevB.47.558", "47", "558-561", 1993),
        _item("10.1103/other", "47", "999", 1993),
    ]
    cands = cc.resolve_citation(
        "Phys. Rev. B 47, 558 (1993)", fetch=lambda _c, _m: items
    )
    assert cands[0]["doi"] == "10.1103/physrevb.47.558"
    assert cands[0]["confidence"] == 1.0
    assert cands[1]["confidence"] < 1.0
    assert cc.pick_unambiguous(cands) == cands[0]


def test_weak_or_tied_matches_are_not_picked() -> None:
    weak = cc.resolve_citation(
        "Phys. Rev. B 47, 558 (1993)",
        fetch=lambda _c, _m: [_item("10.1/x", "12", "1", 2001)],
    )
    assert weak[0]["confidence"] < cc.ACCEPT_CONFIDENCE
    assert cc.pick_unambiguous(weak) is None
    tied = cc.resolve_citation(
        "Phys. Rev. B 47, 558 (1993)",
        fetch=lambda _c, _m: [
            _item("10.1/a", "47", "558", 1993),
            _item("10.1/b", "47", "558", 1993),
        ],
    )
    assert cc.pick_unambiguous(tied) is None


def test_empty_result() -> None:
    assert cc.resolve_citation("garbage", fetch=lambda _c, _m: []) == []


class _FakeStore:
    def __init__(self, refs: list[Any] | None = None) -> None:
        self.locator_calls: list[tuple[str, str]] = []
        self.refs = refs or []
        self.connection = object()
        self.add_link = Mock()
        self.pin_stub_for_fetch = Mock(return_value=False)

    def find_papers_by_locator(self, *, volume: str, page: str) -> list[Any]:
        self.locator_calls.append((volume, page))
        return self.refs

    def tx(self) -> nullcontext[object]:
        return nullcontext(self.connection)

    def fetch_refs_by_ids(
        self, ids: list[int], *, include_deleted: bool
    ) -> dict[int, object]:
        return {99: object()} if 99 in ids and not include_deleted else {}


def _fake_ref(
    rid: int,
    *,
    title: str = "A title",
    journal: str = "Physical Review B",
    year: int | None = 1993,
    pdf: bool = True,
) -> Any:
    return SimpleNamespace(
        id=rid,
        kind="paper",
        slug=None,
        title=title,
        meta={"journal": journal} if journal else {},
        year=year,
        pdf_sha256="deadbeef" if pdf else None,
    )


def _handler(
    monkeypatch: pytest.MonkeyPatch, store: Any | None = None
) -> tuple[PaperHandler, dict[str, Any]]:
    h = PaperHandler(
        hub=cast(Hub, SimpleNamespace(store=store or _FakeStore(), embedder=None))
    )
    cap: dict[str, Any] = {}

    def fake_acquire(**kw: object) -> Response:
        cap.update(kw)
        return Response(body="minted")

    monkeypatch.setattr(h, "acquire", fake_acquire)
    return h, cap


def _crossref_items(items: list[dict[str, Any]]) -> Any:
    """Monkeypatch ``cc.resolve_citation`` onto an injected-fetch closure."""
    real = cc.resolve_citation

    def _resolve(c: str, m: str = "") -> list[dict[str, Any]]:
        return real(c, m, fetch=lambda _c, _m: items)

    return _resolve


def test_put_citation_stubs_single_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    items = [_item("10.1103/PhysRevB.47.558", "47", "558", 1993)]
    monkeypatch.setattr(cc, "resolve_citation", _crossref_items(items))
    h, cap = _handler(monkeypatch)
    h.put(citation="Phys. Rev. B 47, 558 (1993)")
    assert cap["identifier"] == "doi:10.1103/physrevb.47.558"


def test_put_citation_weak_returns_candidates_no_mint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [_item("10.1/x", "12", "1", 2001)]
    monkeypatch.setattr(cc, "resolve_citation", _crossref_items(items))
    h, cap = _handler(monkeypatch)
    resp = h.put(citation="Phys. Rev. B 47, 558 (1993)")
    assert cap == {}
    assert "doi:10.1/x" in resp.body
    assert "conf=" in resp.body


def test_journal_matches() -> None:
    # Author-polluted parse ("Batatia et al., J. Chem. Phys.") still
    # resolves to the held venue; acronyms match too.
    assert cc.journal_matches(
        "Batatia et al., J. Chem. Phys.", "Journal of Chemical Physics"
    )
    assert cc.journal_matches("JCP", "Journal of Chemical Physics")
    assert cc.journal_matches("Phys. Rev. B", "Physical Review B")
    assert not cc.journal_matches("Phys. Rev. B", "Physical Review A")
    assert not cc.journal_matches("Phys. Rev. B", "Atmospheric Chemistry and Physics")
    # No venue text on either side is no counter-evidence.
    assert cc.journal_matches("", "Nature")
    assert cc.journal_matches("Nature", "")


def test_put_citation_held_hit_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    # gr799897: the MACE-MP-0 report — the locator names a held paper,
    # so Crossref is never asked and nothing is minted.
    ref = _fake_ref(
        5619,
        title="A foundation model for atomistic materials chemistry",
        journal="Journal of Chemical Physics",
        year=2025,
    )
    store = _FakeStore([_fake_ref(1, journal="Physical Review B", year=2025), ref])

    def _boom(c: str, m: str = "") -> list[dict[str, Any]]:
        raise AssertionError("Crossref must not run on a held-corpus hit")

    monkeypatch.setattr(cc, "resolve_citation", _boom)
    h = PaperHandler(hub=cast(Hub, SimpleNamespace(store=store, embedder=None)))
    resp = h.put(args={"citation": "Batatia et al., J. Chem. Phys. 163, 184110 (2025)"})
    assert store.locator_calls == [("163", "184110")]
    assert "pa5619" in resp.body
    assert "nothing minted" in resp.body
    assert "held" in resp.body


def test_put_citation_pending_hit_reuses_acquire_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _FakeStore([_fake_ref(1, pdf=False)])
    store.pin_stub_for_fetch.return_value = True
    tag_ops = Mock()
    monkeypatch.setattr(paper, "apply_tag_ops", tag_ops)
    monkeypatch.setattr(cc, "resolve_citation", Mock(side_effect=AssertionError))
    h = PaperHandler(hub=cast(Hub, SimpleNamespace(store=store, embedder=None)))
    resp = h.put(
        args={
            "citation": "Phys. Rev. B 47, 558 (1993)",
            "context_ref_id": 99,
            "reason": "cited in the source",
        },
        tags=["test"],
    )
    assert resp.ref_id == 1
    assert "pinned to front of fetch queue" in resp.body
    store.pin_stub_for_fetch.assert_called_once_with(
        1, conn=store.connection, restamp_min_hours=None
    )
    store.add_link.assert_called_once_with(
        src_ref_id=99,
        dst_ref_id=1,
        relation="related-to",
        set_by="agent",
        meta={"acquire_reason": "cited in the source"},
        conn=store.connection,
    )
    tag_ops.assert_called_once_with(store, "paper", 1, tags=["test"], untags=None)


@pytest.mark.parametrize(
    "refs",
    [
        [_fake_ref(1, journal="Physical Review A")],
        [_fake_ref(1, year=1994)],
        [_fake_ref(1), _fake_ref(2)],
        [_fake_ref(1), *[_fake_ref(i, year=1994) for i in range(2, 11)], _fake_ref(11)],
    ],
    ids=["series-mismatch", "year-mismatch", "ambiguous", "late-competitor"],
)
def test_put_citation_incompatible_or_ambiguous_locator_falls_to_crossref(
    monkeypatch: pytest.MonkeyPatch,
    refs: list[Any],
) -> None:
    items = [_item("10.1103/PhysRevB.47.558", "47", "558", 1993)]
    monkeypatch.setattr(cc, "resolve_citation", _crossref_items(items))
    h, cap = _handler(monkeypatch, store=_FakeStore(refs))
    h.put(citation="Phys. Rev. B 47, 558 (1993)")
    assert cap["identifier"] == "doi:10.1103/physrevb.47.558"


@pytest.mark.parametrize("count", [0, 5])
def test_put_citation_returns_no_match_without_positive_scores(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    # gr799897: five conf=0.00 candidates are noise — "no match" plus
    # the held-corpus / semanticscholar rungs, never "Pick one".
    items = [
        _item(f"10.1/zero{i}", "1", f"{i + 1}", 1901, jt="Atmos. Chem. Phys.")
        for i in range(count)
    ]
    monkeypatch.setattr(cc, "resolve_citation", _crossref_items(items))
    h, cap = _handler(monkeypatch)
    resp = h.put(citation="Batatia et al., J. Chem. Phys. 163, 184110 (2025)")
    assert cap == {}
    assert ("No match" if count else "No Crossref match") in resp.body
    assert "Pick one" not in resp.body
    assert "doi:10.1/zero0" not in resp.body
    assert "semanticscholar" in resp.body
    assert 'search {"t": "paper"' in resp.body
    assert 'create {"path": "paper/put", "doi": "<doi>"}' in resp.body


def test_store_locator_returns_all_live_rows(store: Store) -> None:
    expected = {
        store.insert_ref(
            kind="paper",
            slug=f"citation-locator-{i}",
            title=f"Locator test article {i}",
            provider="manual",
            meta={"volume": "4988", "pages": pages},
        ).id
        for i, pages in enumerate(["E184110", "e184110–184111"] * 6)
    }
    hits = store.find_papers_by_locator(volume="4988", page="e184110")
    assert {ref.id for ref in hits} == expected
    assert not store.find_papers_by_locator(volume="4988", page="e184111")


_WILEY_CITATION = "Adv. Energy Mater. 14, 2302550 (2024)"
_WILEY_DOI = "10.1002/aenm.202302550"


@pytest.mark.parametrize(
    "citation", [_WILEY_CITATION, "Advanced Energy Materials 14, e2302550 (2024)"]
)
def test_put_wiley_citation_checks_constructed_doi_first(
    monkeypatch: pytest.MonkeyPatch, citation: str
) -> None:
    item = _item(_WILEY_DOI, "14", "", 2023, "Advanced Energy Materials")
    locator = cc.parse_citation(citation)["page"]
    item.update(
        title=["Ion Mobility in Crystalline Battery Materials"],
        author=[{"family": "Sotoudeh"}],
        **{"article-number": locator, "published-print": {"date-parts": [[2024]]}},
    )

    def lookup(doi: str, _mailto: str) -> dict[str, Any]:
        assert doi == _WILEY_DOI
        return item

    def unexpected_fuzzy(_citation: str, _mailto: str) -> list[dict[str, Any]]:
        pytest.fail("A verified DOI should bypass the bibliographic query")

    monkeypatch.setattr(crossref, "fetch_message", lookup)
    monkeypatch.setattr(cc, "_fetch_items", unexpected_fuzzy)
    h, cap = _handler(monkeypatch)
    h.put(args={"citation": citation})
    assert cap["identifier"] == f"doi:{_WILEY_DOI}"


@pytest.mark.parametrize("wrong_volume", [False, True])
def test_wiley_doi_miss_falls_back_and_downranks_front_matter(
    wrong_volume: bool,
) -> None:
    article = _item(_WILEY_DOI, "14", "", 2024, "Advanced Energy Materials")
    article["article-number"] = "2302550"
    wrong = {**article, "volume": "13"}
    masthead = _item(
        "10.1002/aenm.masthead", "14", "", 2024, article["container-title"][0]
    )
    masthead.pop("author")
    masthead["title"] = ["Masthead"]
    issue_info = {
        **masthead,
        "DOI": "10.1002/aenm.issue",
        "title": ["Issue Publication Information"],
    }
    candidates = cc.resolve_citation(
        _WILEY_CITATION,
        fetch=lambda _c, _m: [masthead, issue_info, article],
        fetch_doi=lambda _d, _m: wrong if wrong_volume else None,
    )
    assert len(candidates) == 3
    assert candidates[0]["doi"] == _WILEY_DOI
    assert candidates[0]["page"] == "2302550"
    assert cc.pick_unambiguous(candidates) == candidates[0]
    assert all(candidate["confidence"] < 0.75 for candidate in candidates[1:])


def test_wiley_bibliographic_override_skips_default_doi_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_lookup(_doi: str, _mailto: str) -> dict[str, Any]:
        pytest.fail("A bibliographic override must keep the default transport offline")

    monkeypatch.setattr(crossref, "fetch_message", unexpected_lookup)
    assert cc.resolve_citation(_WILEY_CITATION, fetch=lambda _c, _m: []) == []
