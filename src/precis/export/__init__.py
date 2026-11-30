"""Document export engines (LaTeX → Tier-B).

The packaged preamble loads ``fontspec``, so PDF compilation and the CLI's
manual compile hint use LuaLaTeX (``latexmk -lualatex``).
LaTeX prose lowers ordinary letters with ``\\textsubscript`` for Unicode
letter subscripts because Latin Modern lacks the precomposed glyphs.
Adsorbate stars share the literal-star decision with Word and house-style
lint. LaTeX emits remaining prose stars with an explicit centered-star
command so automatic notation and author-escaped stars use the same glyph;
protected math and code keep their original star syntax.
Draft lint and both exporters share the same math plausibility check.
Its numeric arithmetic exception requires a binary operator so a price
followed by a parenthesized year still gets the currency check.
Both exporters warn once per unsupported glyph and identify its first source
chunk. LaTeX admits only mappings supported by its preamble and leaves other
glyphs raw so a missing font glyph stays a render warning. Word uses the same
lint on preprocessed draft text and keeps the original glyphs. Export entry
points that record diagnostics keep a one-line summary on the draft and
clear it on a clean export. Browser downloads leave metadata alone. Lint
updates preserve the draft timestamp used for PDF caching and ordering.

PDF exports allow five minutes by default for large drafts and their
bibliography/glossary passes (gr684953); ``PRECIS_LATEXMK_TIMEOUT_S`` or
an explicit compile timeout can override that budget.

PDF jobs optionally refresh persisted retraction checks (30-day TTL).
Word reads stored decisions. Both render an open notice beside its citation
and retain the retraction year in the reference list for full retractions.
A verdict is scoped to the notice, cited paper and exact revision of its
citing block. Edits require the revised claim to be judged again.

Draft citations and retraction notices use the published bibliography key
when a preprint has been superseded. The retraction report takes its upgrade
count from the draft's original citation targets and checks each resolved
paper once. Passage handles continue to address the held text.

reMarkable uploads share the cloud backoff policy across local and
container rmapi runs. Only rate limits and connection-establishment
failures allow replay because an interrupted upload may already have
created the document.

End-matter sections (each vanishes byte-identically when empty): trust
marks ("Unverified claims", :mod:`._trust_marks`), nanopub "Published
claim artifacts" (:mod:`._nanopub_appendix`), and the "Data package"
appendix (:mod:`._data_package` — 7 pt monospace tables + JSON embedded
in the PDF via ``embedfile`` + a ``data-package.json`` sidecar, generated
from snapshots frozen into figure chunks at mint time so the numbers
always match the plotted pixels).

"AI contributions" is the exception to vanishes-when-empty (gr725421):
every exported manuscript carries the statement. A draft's own
top-level "AI contributions" heading is used as written
(:func:`.walker.has_ai_contributions` — the seeded title chunk never
counts, and a heading nested under it still does); otherwise the export
generates the section from provenance — ``chunk_events.source.writer``
stamps, ``touched``-linked ``agentlog`` runs, the minters and later
content editors on cited ``TAPROOT:claim`` hubs (a trust review is not
drafting), the install's own software record cited whole through the
bibliography, the passage-summarisation call log and configured embedder — one line per
model across every role, ending in a marked line asking the human
authors to state what they checked (:mod:`._ai_contributions`).
Fork creation events credit copying and bound inherited attribution to
the source history visible when the text was copied. On reMarkable, the software
citation uses the same self-contained footnote as body citations.

Inline cite-link group (LaTeX/docx, independent ``doi_links``/
``library_links`` switches, both default on): a ``doi`` hyperlink plus a
per-install library-discovery-search hyperlink appended right after each
citation marker. ``._cite_ids`` holds the shared "DOI, else arXiv id,
else none" lookup both exporters memoize per export; the pure URL
builders live in :mod:`precis.utils.paper_links`.

Abbreviation first-use expansion: :mod:`._abbrev` is the one matcher both
exporters reach through :func:`.walker.term_segments` (which occurrence
defines a short, what is left alone); each exporter only renders the
result (docx text, LaTeX ``\\gls``).

Shared walker (:mod:`.walker`, the export-latex-docx-parity work):
the decisions both document backends must agree on, moved there family by
family; each backend is a ``Renderer`` that only formats. Citations
(numbering, SI resolution, grouping), abbreviation uses, cross-refs (the
section / figure / equation pre-pass) and back matter (which blocks apply,
in ``BACK_MATTER_ORDER``) are there now.
Every move is checked byte-for-byte against
``tests/fixtures/export/golden/``."""

from __future__ import annotations

import logging
from typing import Any

from precis.errors import BadInput

#: Ref kinds a document exporter (LaTeX / docx) will render as a
#: deliverable. A ``plan`` is a reasoning outline — the
#: thread's todo-list + notes, ``corpus_role='none'`` — and is deliberately
#: **not** here: it is rendered whole for the model but never exported.
EXPORTABLE_KINDS: frozenset[str] = frozenset({"draft"})

#: The Word export's "citation machinery" choices, value -> label (the
#: export panel's dropdown text). Only the modes in
#: :data:`IMPLEMENTED_CITATION_MODES` can be built; each later mode lands by
#: adding its value there.
CITATION_MODES: dict[str, str] = {
    "endnote": "EndNote fields",
    "word": "Word citations",
    "zotero": "Zotero fields",
    "plain": "plain text",
}
IMPLEMENTED_CITATION_MODES: tuple[str, ...] = (
    "endnote",
    "word",
    "zotero",
    "plain",
)


def guard_citation_mode(mode: str) -> None:
    """Refuse an unknown ``citations`` value, or a known one not built yet."""
    if mode not in CITATION_MODES:
        raise BadInput(
            f"unknown citations mode {mode!r}",
            next="use one of " + ", ".join(IMPLEMENTED_CITATION_MODES),
        )
    if mode not in IMPLEMENTED_CITATION_MODES:
        raise BadInput(
            f"citations={mode!r} ({CITATION_MODES[mode]}) is not available yet",
            next="use one of " + ", ".join(IMPLEMENTED_CITATION_MODES),
        )


def guard_exportable(ref: Any) -> None:
    """Reject an export whose target ref is not an exportable deliverable.

    The single chokepoint every export entry point (CLI ``precis draft
    export``, the web PDF/Word routes, the ``draft_export`` job) funnels
    through via :func:`~precis.export.latex.export_draft` /
    :func:`~precis.export.docx.export_docx`. A ``plan`` must never leave the
    system as a document."""
    kind = getattr(ref, "kind", None)
    if kind is not None and kind not in EXPORTABLE_KINDS:
        raise BadInput(
            f"{kind} is a reasoning outline, not an exportable deliverable — "
            "only a draft exports to LaTeX/PDF/Word",
            next="export the project's draft (kind='draft'), not its plan",
        )


def guard_no_secrets(store: Any, ref: Any) -> None:
    """Refuse an export whose draft text holds a credential.

    An exported PDF/docx is handed to people outside the system and cannot be
    recalled, so a pasted credential is refused before anything is rendered
    or written. The message names the chunk handle (``dc`` handle) and a
    masked excerpt, never the full match. Called next to
    :func:`guard_exportable` by both exporters (LaTeX/PDF and docx)."""
    from precis.errors import BadInput
    from precis.utils.secret_scan import find_secrets

    fields: list[tuple[str, str | None]] = [
        ("draft title", getattr(ref, "title", None))
    ]
    for c in store.drafts.reading_order(ref.id):
        fields.append((f"chunk {c.handle}", c.text))
    hits: list[str] = []
    total = 0
    for label, text in fields:
        for f in find_secrets(text or ""):
            total += 1
            if len(hits) < 3:
                hits.append(f"{label} line {f.line}: {f.kind} ({f.excerpt_masked})")
    if total:
        more = f" (+{total - len(hits)} more)" if total > len(hits) else ""
        raise BadInput(
            "refusing to export: the draft contains what looks like a "
            "credential -- " + "; ".join(hits) + more,
            next="remove it from the draft (reference it by vault name), then re-export",
        )


def note_export_lint(store: Any, ref: Any, warnings: list[str]) -> None:
    """Record the latest export lint advisory in the draft's metadata panel."""
    lint = [
        warning
        for warning in warnings
        if warning.startswith(("glyph U+", "unbalanced math braces in "))
    ]
    summary = lint[0] if lint else None
    if len(lint) > 1:
        summary = f"{summary} (+{len(lint) - 1} more)"
    try:
        store.set_export_lint_note(ref.id, summary)
    except Exception:
        logging.getLogger(__name__).warning(
            "Could not record export lint for draft %s", ref.id, exc_info=True
        )
