"""``get(kind='draft', id=<slug>, view='cite-gap')`` — the classifier
cite-gap audit (gr690331, paper-writing pipeline: drafts audit the gap
between classifier-relevant papers and what they cite).

Renders :func:`precis.draft.cite_gap.compute_cite_gap`'s report:

* a header naming the declared/derived ``covers`` set;
* the PENDING table — ``topic:<covered>``-tagged papers/patents the draft
  does not cite, ranked ``confidence × recency × support``, each with the
  suggested section (the ``dc<heading>`` whose covers match strongest);
* a footer naming the dismiss door (``args={'cite_gap_dismiss': 'pa<N>'}``
  writes an ``--off-topic-for→`` disposition edge the view and the
  dossier PENDING set both honour).

Pure read, modelled on ``handlers/_integration_view.py``. Slicing goes
through the canonical ``page``/``page_size`` pair (``limit``/``offset``
still accepted as one-release aliases via :func:`slice_window`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from precis.errors import BadInput
from precis.format import render_agent_table
from precis.handlers._interpret import interpreted
from precis.handlers._slice_args import slice_window
from precis.mcpd.verbcall import render_verb
from precis.response import Response

if TYPE_CHECKING:
    from precis.store import Ref, Store

_CITE_GAP_ARG_KEYS = {"page", "page_size", "limit", "offset"}
_DEFAULT_PAGE = 25


def render_cite_gap_view(
    store: Store, ref: Ref, args: dict[str, Any] | None
) -> Response:
    """Render ``view='cite-gap'`` for a draft ``ref``."""
    from precis.draft.cite_gap import compute_cite_gap

    a = dict(args or {})
    unknown = sorted(set(a) - _CITE_GAP_ARG_KEYS)
    if unknown:
        raise BadInput(
            f"view='cite-gap' doesn't take args keys {unknown}",
            next='get {"path": "draft/get", "id": "<slug>", "view": "cite-gap", "page": 1, "page_size": 25}',
        )
    offset, size, readings = slice_window(
        a, where='get {"path": "draft/get", "view": "cite-gap"}', coerce=True
    )
    if size is not None and size < 1:
        raise BadInput(
            f"args page_size must be ≥ 1, got {size}",
            next='get {"path": "draft/get", "id": "<slug>", "view": "cite-gap", "page_size": 25}',
        )

    report = compute_cite_gap(store, ref)
    slug = ref.slug or str(ref.id)

    source_note = {
        "meta": "declared in meta.covers",
        "derived": f"derived from {report.cited_count} cited papers + own topic: tags",
        "none": "(none)",
    }[report.covers_source]
    lines = [
        f"# {slug} — cite-gap",
        "",
        f"covers: {', '.join(report.covers) or '—'} · {source_note}",
    ]
    if report.dismissed_count:
        lines.append(
            f"dismissed: {report.dismissed_count} paper"
            f"{'s' if report.dismissed_count != 1 else ''} already verdicted "
            "(disposition edges)"
        )
    lines.append("")

    pending = report.rows
    if not report.covers:
        lines.append(
            "(no coverage — nothing to audit against. Declare it: "
            'create {"path": "draft/edit", "id": "<slug>", "meta": {"covers": ["<slug>"]}}, '
            "or tag the draft topic:<slug>, or cite papers the classifier "
            "already tagged — ≥20% of cited papers sharing a category covers "
            "it)"
        )
    elif not pending:
        lines.append(
            "(gap closed — every classifier-relevant paper is cited or verdicted)"
        )
    else:
        cap = size if size is not None else _DEFAULT_PAGE
        shown = pending[offset : offset + cap]
        table_rows = [
            {
                "paper": r.handle,
                "title": (r.title or f"(untitled {r.handle})")[:80],
                "topics": ", ".join(r.matched),
                "conf": round(r.confidence, 2),
                "support": r.support,
                "recency": round(r.recency, 2),
                "score": round(r.score, 1),
                "suggest": (
                    f"{r.suggest_dc} §{(r.suggest_title or '')[:40]}"
                    if r.suggest_dc
                    else "—"
                ),
            }
            for r in shown
        ]
        lines.append(
            render_agent_table(
                table_rows,
                schema=[
                    "paper",
                    "title",
                    "topics",
                    "conf",
                    "support",
                    "recency",
                    "score",
                    "suggest",
                ],
            )
        )
        withheld = len(pending) - offset - len(shown)
        if not shown and pending:
            lines.append(f"\n(no rows at offset {offset} — {len(pending)} total)")
        elif offset or withheld:
            span = f"rows {offset + 1}–{offset + len(shown)} of {len(pending)}"
            nxt = ""
            if withheld:
                nxt_off = offset + len(shown)
                nxt_args = (
                    {"page": nxt_off // cap + 1, "page_size": cap}
                    if nxt_off % cap == 0
                    else {"offset": nxt_off, "limit": cap}
                )
                nxt_call = render_verb(
                    "get", "draft", id=slug, view="cite-gap", args=nxt_args
                )
                nxt = f" — next: {nxt_call}"
            lines.append(f"\n({span}{nxt})")

    lines.append("")
    lines.append(
        "(score = classifier confidence × recency (730-day half-life) × "
        "corpus support · suggest = the section heading whose covers match "
        f"strongest · dismiss: {render_verb('put', 'draft', id=str(slug), cite_gap_dismiss='pa<N>', reason='…')}"
        f" "
        "writes an off-topic-for verdict · per-section coverage: "
        'create {"path": "draft/edit", "id": "dc<heading>", "covers": []} · the cite_gap '
        "pass restamps this after classify_topics runs)"
    )
    return interpreted(Response(body="\n".join(lines)), readings)


__all__ = ["render_cite_gap_view"]
