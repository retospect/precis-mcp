"""Document-class scaffolding — genre briefs, section styles, skeletons.

The heading-styles + numbering lock step 4: picking a document genre (``doc_type``) at draft creation
lays down a styled section skeleton to fill, and folds a standing-guidance
line into the project brief so the planner writes in the right register.
Shared by the web ``/drafts/new`` form (``precis_web.routes.drafts``) and
the MCP ``edit(kind='draft', scaffold=…)`` surface (``handlers/draft.py``,
paper-writing pipeline rung 4, `me689904`
§"Document classes") — a genre picked from either surface materialises the
same skeleton, since both read this one table.
"""

from __future__ import annotations

from typing import Any

#: Document types offered by the "+ New draft" form. Each maps to a
#: standing guidance line folded into the project brief (so the planner
#: writes in the right register — the brief is injected as the
#: ``## Project context`` block on every tick) and stashed structurally
#: as ``meta.workspace.doc_type`` for the future export documentclass
#: switch. ``brief`` is "" for the neutral default (adds no guidance).
DOC_TYPES: list[dict[str, str]] = [
    {
        "value": "paper",
        "label": "Research paper",
        "brief": "This is a research paper: an abstract, motivated "
        "introduction, methods/results, and a discussion, with rigorous "
        "citations throughout.",
    },
    {
        "value": "patent",
        "label": "Patent application",
        "brief": "This is a patent application: write in patent register — "
        "a technical field and background, a summary, a detailed description "
        "of embodiments, and numbered claims. Be precise and broad in claim "
        "scope; avoid marketing language.",
    },
    {
        "value": "proposal",
        "label": "Proposal (answers a call)",
        "brief": "This is a funding/grant proposal answering a specific "
        "call. There is no fixed template: mirror the linked call's "
        "required sections exactly (one draft section each) and respect "
        "every section's word limit. Lead with the idea and its impact, "
        "show the team's capability to deliver, and tie each claim to the "
        "call's stated evaluation criteria.",
    },
    {
        "value": "report",
        "label": "Technical report",
        "brief": "This is a technical report: an executive summary up front, "
        "clearly sectioned findings, and concrete recommendations.",
    },
    {
        "value": "review",
        "label": "Review / survey",
        "brief": "This is a review/survey article: synthesise and compare the "
        "literature, organise by theme, and map open problems rather than "
        "presenting new results.",
    },
    {
        "value": "manufacturing",
        "label": "System / manufacturing spec",
        "brief": "This is a system-description / manufacturing document: "
        "describe the design and how it is built, and maintain a components "
        "list where each part is a registry entry with a short name, a "
        "description, its manufacturer part number (MPN), and a datasheet / "
        "ordering link. Register a part once, then refer to it by its short "
        "name or number in the prose; the callout numbers are taken in order "
        "and stay stable.",
    },
    {
        "value": "book",
        "label": "Book / monograph",
        "brief": "Multi-chapter monograph.",
    },
    {
        "value": "summary",
        "label": "Summary / brief",
        "brief": "Short digest / brief — the key points, not a comprehensive review.",
    },
    {
        "value": "article",
        "label": "General article",
        "brief": "",
    },
    {
        "value": "poster",
        "label": "Conference poster (A0)",
        # Section-6 prose register (docs/backlog/draft-poster-genre-and-
        # themes.md): poster prose is read in glances, so it is stricter
        # than llm-facing-prose. A rebrand never touches this — it is
        # genre register, not theme.
        "brief": "This is a conference poster (A0 portrait): prose is read "
        "in glances. No em-dashes; no negation-of-a-strawman openers; no "
        "metaphor doing a noun's work; no instructions to the reader — "
        "state the thing itself. Numbers to at most 2 significant figures "
        "unless the extra figure is load-bearing.",
    },
]
DOC_TYPE_BRIEF: dict[str, str] = {d["value"]: d["brief"] for d in DOC_TYPES}

#: Section styles offered in the per-heading "style ▾" dropdown, keyed by
#: ``doc_type``. Each ``(slug, label)`` sets ``meta.style`` on the heading
#: (the slug is a section-style skill served by ``get(kind=
#: 'skill')``). The picker is scoped to the genre so the menu stays short;
#: the scaffold normally sets these, this is the manual override.
_SCI_SECTION = [
    ("sci-abstract", "Abstract"),
    ("sci-introduction", "Introduction"),
    ("sci-related-work", "Related work"),
    ("sci-methods", "Methods"),
    ("sci-results", "Results"),
    ("sci-discussion", "Discussion"),
    ("sci-conclusion", "Conclusion"),
]
SECTION_STYLES: dict[str, list[tuple[str, str]]] = {
    "patent": [
        ("patent-description", "Description"),
        ("patent-claim", "Claim"),
        ("patent-image-part", "Drawings + parts"),
        ("patent-prior-art", "Prior art"),
        ("patent-abstract", "Abstract"),
    ],
    "paper": _SCI_SECTION,
    "report": _SCI_SECTION,
    "review": [
        ("sci-abstract", "Abstract"),
        ("sci-introduction", "Introduction"),
        ("sci-methods", "Scope & method"),
        ("sci-survey-section", "Synthesis section"),
        ("sci-conclusion", "Conclusion"),
    ],
    "manufacturing": [
        ("sci-abstract", "Overview"),
        ("components", "Components / BOM"),
        ("sci-methods", "Description"),
    ],
    # book/summary reuse the same sci-* styles as their closest existing
    # genre (paper/review) rather than inventing new ones — see SCAFFOLDS
    # below for the per-heading mapping + rationale.
    "book": [
        ("sci-abstract", "Preface"),
        ("sci-introduction", "Introduction"),
        ("sci-related-work", "Background"),
        ("sci-survey-section", "Chapter"),
        ("scene-break", "Scene break"),
        ("sci-conclusion", "Conclusion"),
    ],
    "summary": [
        ("sci-abstract", "Summary"),
        ("sci-results", "Key points"),
        ("sci-methods", "Details"),
    ],
    "poster": [
        ("sci-introduction", "Introduction"),
        ("sci-methods", "Methods"),
        ("sci-results", "Results"),
        ("sci-discussion", "Discussion"),
        ("sci-conclusion", "Conclusions"),
    ],
}


#: One scaffolded section: ``(heading, style)``, or ``(heading, style,
#: extra_meta)`` where the dict merges into the heading chunk's ``meta``
#: — the ``poster`` scaffold uses it for the ``poster_column`` hint
#: (1|2|3) the poster export reads when packing blocks into columns.
ScaffoldSection = tuple[str, str | None] | tuple[str, str | None, dict[str, Any]]

#: The standard section skeleton laid down when a draft of this ``doc_type``
#: is created: an ordered list of ``(heading, style)``.
#: The new-draft flow appends these as styled headings after the title, so
#: picking a genre yields a styled skeleton to fill (each section's style
#: skill then fires when editing under it). Empty/absent → no scaffold.
#: A ``None`` style means "no matching sci-* style" (rather than inventing
#: one) — the section still lands, just without a style skill.
SCAFFOLDS: dict[str, list[ScaffoldSection]] = {
    "patent": [
        ("Field of the Invention", "patent-description"),
        ("Background", "patent-description"),
        ("Summary", "patent-description"),
        ("Brief Description of the Drawings", "patent-image-part"),
        ("Detailed Description", "patent-description"),
        ("Claims", "patent-claim"),
        ("Abstract", "patent-abstract"),
        ("Prior Art / IDS Disclosures", "patent-prior-art"),
    ],
    "paper": [
        ("Abstract", "sci-abstract"),
        ("Introduction", "sci-introduction"),
        ("Related Work", "sci-related-work"),
        ("Methods", "sci-methods"),
        ("Results", "sci-results"),
        ("Discussion", "sci-discussion"),
        ("Conclusion", "sci-conclusion"),
    ],
    "report": [
        ("Executive Summary", "sci-abstract"),
        ("Introduction", "sci-introduction"),
        ("Findings", "sci-results"),
        ("Discussion", "sci-discussion"),
        ("Conclusion", "sci-conclusion"),
    ],
    "review": [
        ("Abstract", "sci-abstract"),
        ("Introduction", "sci-introduction"),
        ("Scope & Method", "sci-methods"),
        ("Synthesis", "sci-survey-section"),
        ("Conclusion", "sci-conclusion"),
    ],
    "manufacturing": [
        ("Overview", "sci-abstract"),
        ("Components", "components"),
        ("Description", "sci-methods"),
    ],
    # book (multi-chapter monograph, paper-writing pipeline rung 4):
    # Preface/Background mirror a paper's Abstract/Related-Work framing
    # role; each numbered chapter is an open-ended synthesis section, the
    # closest existing analog being the review's "Themes"/"Open Problems"
    # (``sci-survey-section``); Bibliography has no sci-* analog (a
    # reference list, not a discussion section) so it is left unstyled
    # rather than inventing a style for one scaffold.
    "book": [
        ("Preface", "sci-abstract"),
        ("Introduction", "sci-introduction"),
        ("Background", "sci-related-work"),
        ("Chapter 1", "sci-survey-section"),
        ("Chapter 2", "sci-survey-section"),
        ("Chapter 3", "sci-survey-section"),
        ("Conclusion", "sci-conclusion"),
        ("Bibliography", None),
    ],
    # summary (short digest, distinct from the comprehensive `review`):
    # Summary parallels a report's Executive Summary; Key Points mirrors
    # Findings (``sci-results``); Details is the substantive body, the
    # closest analog being a methods/description section
    # (``sci-methods``); References has no sci-* analog, left unstyled
    # (same reasoning as book's Bibliography above).
    "summary": [
        ("Summary", "sci-abstract"),
        ("Key Points", "sci-results"),
        ("Details", "sci-methods"),
        ("References", None),
    ],
    # poster (A0 conference poster): sections become beamer ``block``s
    # packed into the template's three stretch columns; ``poster_column``
    # is the per-block column hint the export reads (1-based). Reading
    # order: motivate+method in column 1, results in column 2 (the widest
    # reading position), wrap-up + references in column 3.
    "poster": [
        ("Introduction", "sci-introduction", {"poster_column": 1}),
        ("Methods", "sci-methods", {"poster_column": 1}),
        ("Results", "sci-results", {"poster_column": 2}),
        ("Discussion", "sci-discussion", {"poster_column": 2}),
        ("Conclusions", "sci-conclusion", {"poster_column": 3}),
        ("References", None, {"poster_column": 3}),
    ],
}


def section_styles_for(doc_type: str) -> list[tuple[str, str]]:
    """The section styles to offer for a genre (empty → no dropdown)."""
    return SECTION_STYLES.get(doc_type, [])


#: A ``doc_type`` whose root scaffold skill ships under a *different* slug.
#: Every other genre maps to a same-named skill (``patent`` → ``patent``,
#: ``paper-review`` → ``paper-review``) and needs no entry; a genre absent
#: from the map with no same-named skill (``proposal``, ``report``, …) has
#: no shipped scaffold and surfaces nothing.
DOC_SCAFFOLD_SLUGS: dict[str, str] = {
    "paper": "paper-research",
    "review": "paper-review",
}


def scaffold_skill_slug(doc_type: str) -> str | None:
    """The root scaffold skill slug for a genre, or ``None`` when none
    ships. The genre (``meta.workspace.doc_type``) selects the thin root
    skill that lists the standard sections as prose; the planner injects
    it at assembly time (the ``doc-scaffold`` prompt module), so a draft
    whose workspace names a shipped scaffold surfaces it on every tick."""
    if not doc_type:
        return None
    slug = DOC_SCAFFOLD_SLUGS.get(doc_type, doc_type)
    from precis.utils.skill_common import skill_exists

    return slug if skill_exists(slug) else None
