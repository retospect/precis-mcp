"""The draft citation table (gr725269): one row per cited paper.

The export pane says "2 cited papers have never been checked" but not
which, or why. This collates every paper a draft cites (direct cites and
the evidence papers behind cited findings) into one row each: short
reference, full text held or missing, retraction state with its last
check, the reason a check cannot run, and every place in the draft that
cites it. Two surfaces read it: the web page ``/drafts/<id>/citations``
and the MCP view ``get(kind='draft', id=<slug>, view='cited-papers')``.

**One cited set.** Rows come from
:func:`precis.export.retraction.draft_retraction_report`, the walk the
export pane and the export end matter count, so this table's totals are
the pane's. The citing places come from
:func:`precis.export.cite_targets.retraction_targets`, the per-block
resolver the reader's retraction triangle uses, mapped through the same
preprint-to-published remap.

**Status codes, not prose** (the MCP surface's contract):

- ``check``: ``retracted`` / ``notice`` (correction or expression of
  concern) / ``clean`` (checked within :data:`RETRACTION_TTL_DAYS`) /
  ``stale`` (checked, longer ago) / ``never``.
- ``reason``, why a check cannot run or gave no answer: ``no_doi`` (the
  check needs a DOI), ``doi_not_found`` (the DOI does not resolve),
  ``no_answer`` (the last check this press got no upstream answer), else
  empty.

``check_citations`` is the "check now" action: a TTL-gated (or forced, for
one paper) retraction check over a bounded set, then the table again.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from precis.export.retraction import (
    SOFT_STATUSES,
    CitedPaper,
    DraftRetractionReport,
    cited_paper_refs,
    draft_retraction_report,
    select_for_check,
)
from precis.ingest.provenance import RETRACTION_TTL_DAYS
from precis.utils import handle_registry
from precis.utils.short_cite import short_cite

#: Row filters shared by the page (``?only=``) and the MCP view
#: (``args={'only': …}``).
FILTERS: tuple[str, ...] = ("unchecked", "retracted", "missing")

#: How many papers one "check all unchecked" press re-checks: the
#: retraction-watch button's own per-press budget.
CHECK_CAP = 40

#: What answered a check, by state. A notice names its own source.
_CLEAN_SOURCE = "crossref+retraction-watch"

#: Problems first: flagged, then unanswerable, then unchecked, then fine.
_CHECK_RANK = {"retracted": 0, "notice": 1, "never": 3, "stale": 4, "clean": 5}


@dataclass(frozen=True, slots=True)
class CitingPlace:
    """One draft block citing a paper: its handle, the heading it sits
    under, and the token as written (``pa12``, ``fi7`` for a finding)."""

    dc: str
    section: str
    label: str


@dataclass(frozen=True, slots=True)
class CitationRow:
    """One cited paper, collated."""

    paper: CitedPaper
    short_ref: str
    year: int | None
    fulltext: bool
    check: str
    reason: str
    source: str
    places: list[CitingPlace] = field(default_factory=list)

    @property
    def handle(self) -> str:
        return handle_registry.format_handle("paper", self.paper.ref_id)

    @property
    def unchecked(self) -> bool:
        return self.check in ("never", "stale")

    @property
    def flagged(self) -> bool:
        return self.check in ("retracted", "notice")

    @property
    def checkable(self) -> bool:
        """A retraction check can run: it needs a DOI."""
        return self.paper.has_doi

    def matches(self, only: str | None) -> bool:
        if only == "unchecked":
            return self.unchecked
        if only == "retracted":
            return self.flagged
        if only == "missing":
            return not self.fulltext
        return True

    def sort_key(self) -> tuple[int, int, str]:
        rank = _CHECK_RANK[self.check]
        if self.reason and not self.flagged:
            rank = 2
        return (rank, 0 if not self.fulltext else 1, self.short_ref.lower())


@dataclass(frozen=True, slots=True)
class CitationTable:
    rows: list[CitationRow]
    unresolved: list[str]
    report: DraftRetractionReport

    def filtered(self, only: str | None) -> list[CitationRow]:
        return [r for r in self.rows if r.matches(only)]

    def counts(self) -> dict[str, int]:
        return {
            "total": len(self.rows),
            "unchecked": sum(r.unchecked for r in self.rows),
            "retracted": sum(r.flagged for r in self.rows),
            "missing": sum(not r.fulltext for r in self.rows),
        }


def check_state(paper: CitedPaper, *, now: datetime | None = None) -> str:
    """The row's ``check`` code (see module docstring)."""
    if paper.status == "retracted":
        return "retracted"
    if (paper.status or "") in SOFT_STATUSES:
        return "notice"
    if paper.checked_at is None:
        return "never"
    cutoff = (now or datetime.now(UTC)) - timedelta(days=RETRACTION_TTL_DAYS)
    at = paper.checked_at
    if isinstance(at, datetime) and at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return "clean" if isinstance(at, datetime) and at >= cutoff else "stale"


def check_reason(paper: CitedPaper) -> str:
    """The row's ``reason`` code (see module docstring)."""
    if not paper.has_doi:
        return "no_doi"
    if paper.doi_invalid:
        return "doi_not_found"
    if paper.outcome == "unchecked":
        return "no_answer"
    return ""


def _places_by_paper(store: Any, ref: Any) -> dict[int, list[CitingPlace]]:
    """Every block citing each paper, in reading order, keyed by the
    cited ref id (before the preprint remap)."""
    from precis.export.cite_targets import retraction_targets

    out: dict[int, list[CitingPlace]] = {}
    cache: dict[Any, Any] = {}
    section = ""
    for chunk in store.drafts.reading_order(ref.id):
        text = chunk.text or ""
        if chunk.chunk_kind == "heading":
            section = " ".join(text.lstrip("#").split())
            continue
        seen: set[tuple[int, str]] = set()
        for label, paper in retraction_targets(store, text, cache):
            key = (paper.id, label)
            if key in seen:
                continue
            seen.add(key)
            out.setdefault(paper.id, []).append(
                CitingPlace(dc=chunk.dc, section=section, label=label)
            )
    return out


def _remap_places(
    store: Any, raw: dict[int, list[CitingPlace]]
) -> dict[int, list[CitingPlace]]:
    """Fold places onto the published target a cited preprint was
    upgraded to, the way :func:`cited_paper_refs` folds the rows."""
    from precis.taproot.cite import bibliographic_targets

    remap = bibliographic_targets(store, list(raw)) if raw else {}
    out: dict[int, list[CitingPlace]] = {}
    for ref_id, places in raw.items():
        out.setdefault(remap.get(ref_id, ref_id), []).extend(places)
    return out


def build_citation_table(
    store: Any,
    ref: Any,
    *,
    report: DraftRetractionReport | None = None,
) -> CitationTable:
    """Collate the draft's cited papers. ``report`` reuses a walk the
    caller already ran (the check action); otherwise a read-only one."""
    if report is None:
        report = draft_retraction_report(store, ref)
    ids = [p.ref_id for p in report.papers]
    refs = store.fetch_refs_by_ids(ids) if ids else {}
    held = store.chunks.ref_ids_with_chunks(ids) if ids else set()
    notices = store.retraction_notices_bulk(ids) if ids else {}
    places = _remap_places(store, _places_by_paper(store, ref))
    now = datetime.now(UTC)
    rows = []
    for paper in report.papers:
        found = refs.get(paper.ref_id)
        check = check_state(paper, now=now)
        source = ""
        if check in ("retracted", "notice"):
            summaries = [
                n.source_summary
                for n in notices.get(paper.ref_id, [])
                if n.source_summary
            ]
            source = summaries[0] if summaries else "crossref"
        elif check in ("clean", "stale"):
            source = _CLEAN_SOURCE
        rows.append(
            CitationRow(
                paper=paper,
                short_ref=short_cite(found) if found is not None else paper.slug,
                year=getattr(found, "year", None),
                fulltext=paper.ref_id in held,
                check=check,
                reason=check_reason(paper),
                source=source,
                places=places.get(paper.ref_id, []),
            )
        )
    rows.sort(key=CitationRow.sort_key)
    return CitationTable(rows=rows, unresolved=report.unresolved, report=report)


def check_citations(
    store: Any,
    ref: Any,
    *,
    ref_ids: Collection[int] | None = None,
    mailto: str | None = None,
) -> tuple[CitationTable, int]:
    """Run retraction checks, then collate. ``ref_ids`` names the papers
    to check (forced past the TTL: the user asked for these); ``None``
    checks the unchecked ones, neediest first, at most :data:`CHECK_CAP`
    per call. Returns the table and how many papers were checked."""
    upgrades: list[int] = []
    refs, _unresolved = cited_paper_refs(store, ref, upgrades=upgrades)
    if ref_ids is None:
        cutoff = datetime.now(UTC) - timedelta(days=RETRACTION_TTL_DAYS)
        due = [
            r
            for r in refs
            if (at := getattr(r, "retraction_checked_at", None)) is None or at < cutoff
        ]
        selected = select_for_check(due, CHECK_CAP)
        force = False
    else:
        wanted = set(ref_ids)
        selected = [r for r in refs if r.id in wanted]
        force = True
    report = draft_retraction_report(
        store,
        ref,
        cited_slugs=[r.slug for r in refs],
        check_slugs=[r.slug for r in selected],
        upgrade_targets=upgrades,
        check=bool(selected),
        force=force,
        mailto=mailto,
    )
    return build_citation_table(store, ref, report=report), len(selected)


__all__ = [
    "CHECK_CAP",
    "FILTERS",
    "CitationRow",
    "CitationTable",
    "CitingPlace",
    "build_citation_table",
    "check_citations",
    "check_reason",
    "check_state",
]
