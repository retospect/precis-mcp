"""``get(kind='draft', id=<slug>, view='cited-papers')`` — the draft
citation table over MCP (gr725269).

One row per cited paper from :mod:`precis.export.citation_table`, the
same table the web page ``/drafts/<id>/citations`` shows: paper handle,
short reference, full text held, retraction ``check`` code with its last
check and the database that answered, the ``reason`` code when a check
cannot run, the citing blocks as chunk handles, and the exact next call
to check or fetch the paper. Problems sort first.

``args={'only': 'unchecked'|'retracted'|'missing'}`` filters rows (same
filters as the page). ``args={'check': 'pa<id>'}`` re-checks that paper
past the TTL first; ``args={'check': 'unchecked'}`` checks the unchecked
papers, at most :data:`~precis.export.citation_table.CHECK_CAP` per call.
A check stamps the paper's retraction state (and any notice found), the
same write the web "check now" button makes; without ``check`` the view
is a read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from precis import settings
from precis.errors import BadInput
from precis.export.citation_table import (
    CHECK_CAP,
    FILTERS,
    CitationRow,
    build_citation_table,
    check_citations,
)
from precis.format import render_agent_table
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.utils import handle_registry

if TYPE_CHECKING:
    from precis.store import Ref, Store

_SCHEMA = [
    "paper",
    "ref",
    "fulltext",
    "check",
    "checked_at",
    "source",
    "reason",
    "cited_in",
    "next_check",
    "next_fetch",
]


def _view_call(slug: str, **extra: Any) -> str:
    return render_verb("get", "draft", id=slug, view="cited-papers", args=extra)


def _next_check(row: CitationRow, slug: str) -> str:
    if not row.checkable:
        paper_id = row.paper.slug or row.handle
        return f"{render_verb('edit', 'paper', id=paper_id, doi='<doi>')}"
    return _view_call(slug, check=row.handle)


def _next_fetch(row: CitationRow) -> str:
    if row.fulltext:
        return ""
    if row.paper.doi:
        return f"{render_verb('put', 'paper', doi=row.paper.doi)}"
    paper_id = row.paper.slug or row.handle
    return f"{render_verb('put', 'paper', id=paper_id, pdf_url='<url>')}"


def _row(row: CitationRow, slug: str) -> dict[str, str]:
    at = row.paper.checked_at
    return {
        "paper": row.handle,
        "ref": row.short_ref,
        "fulltext": "held" if row.fulltext else "missing",
        "check": row.check,
        "checked_at": at.isoformat() if hasattr(at, "isoformat") else str(at or ""),
        "source": row.source,
        "reason": row.reason,
        "cited_in": " ".join(
            f"{p.dc}({p.label})" if p.label != row.handle else p.dc for p in row.places
        ),
        "next_check": _next_check(row, slug),
        "next_fetch": _next_fetch(row),
    }


def _parse_check(raw: Any) -> str | int | None:
    if raw is None:
        return None
    value = str(raw).strip()
    if value == "unchecked":
        return value
    parsed = handle_registry.parse(value)
    if parsed is None or parsed[0] != "paper" or parsed[1]:
        raise BadInput(
            f"check={raw!r} is neither 'unchecked' nor a paper handle",
            next='"check": "pa<id>" or "check": "unchecked"',
        )
    return parsed[2]


def render_cited_papers_view(
    store: Store, ref: Ref, args: dict[str, Any] | None = None
) -> Response:
    """Render the citation table, after a check when ``args`` asks."""
    a = args or {}
    only = a.get("only")
    if only is not None and only not in FILTERS:
        raise BadInput(
            f"only={only!r} is not a filter",
            next=f"args={{'only': one of {list(FILTERS)}}}",
        )
    check = _parse_check(a.get("check"))
    slug = str(ref.slug or ref.id)
    checked_line = ""
    if check is None:
        table = build_citation_table(store, ref)
    else:
        mailto = settings.get_str("contact.crossref_mailto") or settings.get_str(
            "contact.polite_email"
        )
        table, n = check_citations(
            store,
            ref,
            ref_ids=None if check == "unchecked" else [int(check)],
            mailto=mailto,
        )
        checked_line = f"checked {n} paper(s) this call (cap {CHECK_CAP})."
    counts = table.counts()
    rows = table.filtered(only)
    lines = [f"# {slug} — cited papers", ""]
    lines.append(
        f"{counts['total']} cited · {counts['retracted']} retracted or noticed · "
        f"{counts['unchecked']} not checked within 30 d · "
        f"{counts['missing']} full text missing"
        + (f" · showing only={only} ({len(rows)})" if only else "")
    )
    if checked_line:
        lines.append(checked_line)
    if table.unresolved:
        lines.append("unresolved cites: " + ", ".join(table.unresolved))
    lines.append("")
    lines.append(
        render_agent_table([_row(r, slug) for r in rows], schema=_SCHEMA)
        if rows
        else "(none)"
    )
    if counts["unchecked"]:
        lines.append("")
        lines.append("next: " + _view_call(slug, check="unchecked"))
    return Response(body="\n".join(lines).rstrip() + "\n")
