"""The draft citation table (gr725269): ``precis.export.citation_table``
and its MCP view ``get(kind='draft', view='cited-papers')``.

DB-free: the retraction walk and the per-block resolver are stubbed, so
these pin the collation, the status/reason codes, the filters and the
next calls, not the walk itself (``tests/test_export_retraction.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from precis.errors import BadInput
from precis.export import citation_table as ct
from precis.export import cite_targets
from precis.export.retraction import CitedPaper, DraftRetractionReport
from precis.handlers import _cited_papers_view as view
from precis.store._retraction_ops import RetractionNotice
from precis.taproot import cite as taproot_cite

NOW = datetime.now(UTC)
_NO_STORE: Any = None  # the view never touches the store once stubbed


def _paper(ref_id: int, **kw: Any) -> CitedPaper:
    return CitedPaper(ref_id=ref_id, slug=f"p{ref_id}", title=f"Paper {ref_id}", **kw)


class _Store:
    def __init__(self, held: set[int], notices: dict[int, list[Any]]) -> None:
        self.held = held
        self.notices = notices
        self.chunks = self
        self.drafts = self

    def reading_order(self, ref_id: int) -> list[Any]:
        return [
            SimpleNamespace(dc="dc1", chunk_kind="heading", text="Intro"),
            SimpleNamespace(dc="dc2", chunk_kind="paragraph", text="A [pa1] [fi9]"),
            SimpleNamespace(dc="dc3", chunk_kind="heading", text="Methods"),
            SimpleNamespace(dc="dc4", chunk_kind="paragraph", text="B [pa3]"),
        ]

    def fetch_refs_by_ids(self, ids: list[int]) -> dict[int, Any]:
        return {
            i: SimpleNamespace(
                id=i,
                slug=f"p{i}",
                title=f"Paper {i}",
                authors=[{"family": f"A{i}"}],
                year=2020,
            )
            for i in ids
        }

    def ref_ids_with_chunks(self, ids: list[int]) -> set[int]:
        return self.held & set(ids)

    def retraction_notices_bulk(self, ids: list[int]) -> dict[int, list[Any]]:
        return {i: self.notices[i] for i in ids if i in self.notices}


def _targets(store: Any, text: str, cache: dict[Any, Any]) -> list[tuple[str, Any]]:
    out = []
    if "[pa1]" in text:
        out.append(("pa1", SimpleNamespace(id=1)))
    if "[fi9]" in text:
        # a finding cite resolves to its evidence papers
        out.append(("fi9", SimpleNamespace(id=2)))
        out.append(("fi9", SimpleNamespace(id=7)))  # a preprint, remapped to 3
    if "[pa3]" in text:
        out.append(("pa3", SimpleNamespace(id=3)))
    return out


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> ct.CitationTable:
    report = DraftRetractionReport(
        papers=[
            _paper(1, doi="10.1/a", checked_at=NOW - timedelta(days=2)),
            _paper(2, doi=None),
            _paper(3, doi="10.1/c", status="retracted", checked_at=NOW),
            _paper(4, doi="10.1/d", checked_at=NOW - timedelta(days=90)),
        ],
        unresolved=["ghost"],
    )
    monkeypatch.setattr(ct, "draft_retraction_report", lambda store, ref, **kw: report)
    monkeypatch.setattr(cite_targets, "retraction_targets", _targets)
    monkeypatch.setattr(
        taproot_cite,
        "bibliographic_targets",
        lambda store, ids: {7: 3} if 7 in ids else {},
    )
    notice = RetractionNotice(
        3, "retracted", "Notice", None, None, None, None, None, "rw"
    )
    store = _Store(held={1, 3}, notices={3: [notice]})
    return ct.build_citation_table(store, SimpleNamespace(id=50, slug="nt"))


def test_rows_carry_codes_and_sort_problems_first(table: ct.CitationTable) -> None:
    by_id = {r.paper.ref_id: r for r in table.rows}
    assert [r.paper.ref_id for r in table.rows] == [3, 2, 4, 1]
    assert (by_id[3].check, by_id[3].source) == ("retracted", "rw")
    assert (by_id[2].check, by_id[2].reason) == ("never", "no_doi")
    assert not by_id[2].checkable and not by_id[2].fulltext
    assert by_id[4].check == "stale"
    assert (by_id[1].check, by_id[1].source) == ("clean", "crossref+retraction-watch")
    assert by_id[1].short_ref == "A1'20"
    assert table.unresolved == ["ghost"]


def test_citing_places_carry_section_and_remap_preprints(
    table: ct.CitationTable,
) -> None:
    by_id = {r.paper.ref_id: r for r in table.rows}
    assert by_id[1].places == [ct.CitingPlace("dc2", "Intro", "pa1")]
    assert by_id[2].places == [ct.CitingPlace("dc2", "Intro", "fi9")]
    # the preprint pa7 cited through fi9 folds onto its published pa3
    assert {(p.dc, p.section) for p in by_id[3].places} == {
        ("dc4", "Methods"),
        ("dc2", "Intro"),
    }
    assert by_id[4].places == []


def test_filters_and_counts(table: ct.CitationTable) -> None:
    assert [r.paper.ref_id for r in table.filtered("unchecked")] == [2, 4]
    assert [r.paper.ref_id for r in table.filtered("retracted")] == [3]
    assert [r.paper.ref_id for r in table.filtered("missing")] == [2, 4]
    assert table.counts() == {"total": 4, "unchecked": 2, "retracted": 1, "missing": 2}


def test_reason_codes() -> None:
    assert ct.check_reason(_paper(1, doi="10.1/x", doi_status="not_found")) == (
        "doi_not_found"
    )
    assert ct.check_reason(_paper(1, doi="10.1/x", outcome="unchecked")) == "no_answer"
    assert ct.check_reason(_paper(1, doi="10.1/x", outcome="checked")) == ""
    assert ct.check_state(_paper(1, status="corrected")) == "notice"


def test_mcp_view_rows_and_next_calls(
    table: ct.CitationTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(view, "build_citation_table", lambda store, ref: table)
    ref: Any = SimpleNamespace(id=50, slug="nt")
    body = view.render_cited_papers_view(_NO_STORE, ref, None).body
    assert "4 cited" in body and "unresolved cites: ghost" in body
    assert (
        'get {"path": "draft/get", "id": "nt", "view": "cited-papers", "check": "pa4"}'
        in body
    )
    assert 'create {"path": "paper/edit", "id": "p2", "doi": "<doi>"}' in body
    assert 'create {"path": "paper/put", "id": "p2", "pdf_url": "<url>"}' in body
    assert 'create {"path": "paper/put", "doi": "10.1/d"}' in body
    assert "dc2(fi9)" in body
    assert (
        'next: get {"path": "draft/get", "id": "nt", "view": "cited-papers", ' in body
    )

    only = view.render_cited_papers_view(_NO_STORE, ref, {"only": "retracted"}).body
    assert (
        "pa3" in only and "A1'20" not in only and "showing only=retracted (1)" in only
    )


def test_mcp_view_check_routes_to_check_citations(
    table: ct.CitationTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def fake_check(store: Any, ref: Any, *, ref_ids: Any, mailto: Any) -> Any:
        seen.append(ref_ids)
        return table, 1

    monkeypatch.setattr(view, "check_citations", fake_check)
    ref: Any = SimpleNamespace(id=50, slug="nt")
    body = view.render_cited_papers_view(_NO_STORE, ref, {"check": "pa4"}).body
    view.render_cited_papers_view(_NO_STORE, ref, {"check": "unchecked"})
    assert seen == [[4], None]
    assert "checked 1 paper(s) this call" in body
    with pytest.raises(BadInput):
        view.render_cited_papers_view(_NO_STORE, ref, {"check": "dc4"})
    with pytest.raises(BadInput):
        view.render_cited_papers_view(_NO_STORE, ref, {"only": "nope"})


def test_check_citations_selects_due_papers(monkeypatch: pytest.MonkeyPatch) -> None:
    refs = [
        SimpleNamespace(id=1, slug="p1", retraction_checked_at=NOW),
        SimpleNamespace(id=2, slug="p2", retraction_checked_at=None),
        SimpleNamespace(
            id=3, slug="p3", retraction_checked_at=NOW - timedelta(days=40)
        ),
    ]
    calls: list[dict[str, Any]] = []

    def fake_report(store: Any, ref: Any, **kw: Any) -> DraftRetractionReport:
        calls.append(kw)
        return DraftRetractionReport()

    monkeypatch.setattr(ct, "cited_paper_refs", lambda store, ref, upgrades: (refs, []))
    monkeypatch.setattr(ct, "draft_retraction_report", fake_report)
    monkeypatch.setattr(
        ct,
        "build_citation_table",
        lambda store, ref, report: ct.CitationTable([], [], report),
    )
    _, n = ct.check_citations(object(), object())
    assert n == 2 and calls[-1]["check_slugs"] == ["p2", "p3"]
    assert calls[-1]["force"] is False
    _, n = ct.check_citations(object(), object(), ref_ids=[1])
    assert n == 1 and calls[-1]["check_slugs"] == ["p1"] and calls[-1]["force"] is True
