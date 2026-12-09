"""Markdown / JSON report renderer for ``ProvenanceResult``.

Renders the four-severity-tier report (🔴 blockers / 🟠 review /
🟡 corrections / 🟢 info, + an Unknown section — malformed or
unresolvable DOIs surface there rather than as errors). Pure
formatting — no DB access, no I/O. Takes one ``ProvenanceResult`` (single-DOI
path) or a list of them (Phase 2 batch path) and returns a string.

Views:

- (default) — full triaged markdown report
- ``blockers`` — only 🔴 + 🟠 entries; other tiers collapsed to a count
- ``json``    — structured payload for downstream tooling
- ``verify``  — default report PLUS a Metadata mismatch section
  surfacing supplied-vs-Crossref diffs from the Phase 2.5
  verification step
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from typing import Any, Literal

from precis.ingest.provenance import (
    CandidateMatch,
    Notice,
    ProvenanceResult,
    Severity,
    TransitiveCiteFinding,
)
from precis.utils.authors import author_names

View = Literal["default", "blockers", "json", "verify", "exists"]

_VALID_VIEWS: tuple[View, ...] = ("default", "blockers", "json", "verify", "exists")

#: What a check on a copied database says about the local store: nothing is
#: written, so a held paper is not stamped and no notice ref is created.
COPIED_NOTE = (
    "Not written to the local store: paper is not on the new layout yet, "
    "so a held paper was not stamped."
)

_SEVERITY_GLYPH: dict[Severity, str] = {
    "blocker": "🔴",
    "review": "🟠",
    "note": "🟡",
    "info": "🟢",
}

_SEVERITY_LABEL: dict[Severity, str] = {
    "blocker": "Blocker",
    "review": "Review",
    "note": "Correction",
    "info": "Info",
}


def _title_claims_retraction(title: str | None) -> bool:
    """True if the paper title itself flags a retraction.

    Crossref sometimes prepends a marker (``RETRACTED:``, ``[RETRACTED]``,
    ``Retracted Article: ...``) to a paper's title ahead of depositing the
    proper ``update-to`` relation, and the local Retraction Watch cache can
    be empty/stale too — leaving ``notices`` empty even though the title
    itself says the paper is retracted. That's the exact gap a plain "🟢
    Clean" render papers over (gr311334): an agent skimming the emoji never
    reads the title. Checked at render time, not persisted.
    """
    if not title:
        return False
    stripped = title.strip().lstrip("[({").strip()
    return stripped.upper().startswith("RETRACTED")


_TITLE_RETRACTION_WARNING = (
    "title claims retraction but no notice found — treat as retracted "
    "until verified (likely a Crossref pre-CrossMark deposit gap or an "
    "empty local Retraction Watch cache; see gr311334)"
)


def _format_authors(authors: list[dict[str, str]] | None) -> str:
    """Render an author list as ``Smith, J., Doe, A.`` or fall back to ``—``."""
    if not authors:
        return "—"
    names = author_names(authors, order="sortable")
    if not names:
        return "—"
    if len(names) <= 3:
        return ", ".join(names)
    return f"{', '.join(names[:3])} et al."


def _format_notice_line(notice: Notice) -> str:
    """One bullet per notice — type, notice DOI, date, local slug.

    Type label resolution (Phase 6.1):
    - ``update_type`` populated → Crossref-derived notice; use the
      Crossref type string (``retraction``, ``corrigendum``, …)
    - ``update_type`` empty → RW-only synthesised notice (publisher
      never deposited a Crossref ``update-to`` relation); use the
      RW ``notice_nature`` instead, prefixed ``(RW)`` so the reader
      knows the source.

    Notice DOI is omitted when empty — common for older retractions
    in RW where the notice itself has no DOI on file.

    When ``rw_reasons`` is non-empty, the reason codes appear
    indented under the main line. RW codes typically start with ``+``
    (``+Falsification/Fabrication of Data``); rendered verbatim.
    """
    parts: list[str] = []
    glyph = _SEVERITY_GLYPH[notice.severity]
    if notice.update_type:
        parts.append(f"{glyph} **{notice.update_type}**")
    elif notice.rw_notice_nature:
        # RW-only synthesised notice — make the source explicit so a
        # reader knows Crossref didn't have this entry on file.
        parts.append(f"{glyph} **{notice.rw_notice_nature}** (RW)")
    else:
        # Defensive: shouldn't happen (classifier dropped unrecognised
        # natures) but keeps the line readable if it does.
        parts.append(f"{glyph} **notice**")
    if notice.notice_date is not None:
        parts.append(notice.notice_date.strftime("%Y-%m-%d"))
    if notice.notice_doi:
        parts.append(f"notice DOI: `{notice.notice_doi}`")
    if notice.rw_record_id is not None:
        parts.append(f"Retraction Watch Record ID: {notice.rw_record_id}")
    if notice.persisted_ref_id is not None:
        parts.append(f"notice: pa{notice.persisted_ref_id}")
    main = "- " + " · ".join(parts)
    if notice.rw_reasons:
        # Indent the reasons under the main bullet so multi-reason
        # notices stay visually grouped. Long lists truncated to 5
        # to keep the report scannable; the JSON view always carries
        # the full list.
        shown = notice.rw_reasons[:5]
        extra = (
            ""
            if len(notice.rw_reasons) <= 5
            else f" (+{len(notice.rw_reasons) - 5} more)"
        )
        reasons_line = "  - **Reasons:** " + "; ".join(shown) + extra
        return main + "\n" + reasons_line
    return main


def _severity_action(severity: Severity) -> str:
    """Short action prompt the model can lean on when rendering."""
    if severity == "blocker":
        return (
            "**Action**: do not cite this paper without addressing the "
            "retraction. Drop the citation or replace the supporting "
            "argument."
        )
    if severity == "review":
        return (
            "**Action**: re-read. Check whether your argument depends on "
            "the contested claim — the paper is under investigation but "
            "has not been retracted."
        )
    if severity == "note":
        return (
            "**Action**: skim the correction notice — most corrigenda "
            "are housekeeping (author affiliation, typo in an equation) "
            "but some change substantive claims."
        )
    return ""


def render_single(result: ProvenanceResult, *, copied: bool = False) -> str:
    """Render one ``ProvenanceResult`` as a markdown document.

    ``copied`` replaces the "ingest the paper first" advice, which a copied
    database cannot follow, with :data:`COPIED_NOTE`.
    """
    lines: list[str] = []
    lines.append(f"# Provenance check — `{result.doi}`")
    lines.append("")

    if result.status == "malformed":
        lines.append(
            "**Status**: malformed DOI — input does not match the "
            "``10.<registrant>/<suffix>`` shape. No HTTP call was made."
        )
        return "\n".join(lines) + "\n"

    if result.status == "unknown":
        lines.append(
            "**Status**: unverified — Crossref has no record for this DOI. "
            "It may be registered with another agency, such as DataCite."
        )
        if result.candidates:
            lines.append("")
            lines.extend(_render_candidate_hints(result.candidates))
        return "\n".join(lines) + "\n"

    if result.status == "check_failed":
        lines.append(f"**Status**: check failed — {result.error or 'unknown error'}.")
        lines.append("")
        lines.append("Crossref returned a transport error. Try again later.")
        return "\n".join(lines) + "\n"

    # status == "ok"
    if result.paper_title:
        lines.append(f"**Title**: {result.paper_title}")
    if result.paper_authors:
        lines.append(f"**Authors**: {_format_authors(result.paper_authors)}")
    if result.paper_year is not None:
        lines.append(f"**Year**: {result.paper_year}")
    if result.error:
        # Phase 6.1: Crossref failed but we still produced a report
        # from the local RW cache. Flag the degraded source so the
        # reader knows the live record wasn't consulted.
        lines.append("")
        lines.append(
            f"_⚠️ Crossref unavailable ({result.error}); "
            "report assembled from the local Retraction Watch cache._"
        )
    lines.append("")

    overall = result.overall_severity
    glyph = _SEVERITY_GLYPH[overall]
    label = _SEVERITY_LABEL[overall]
    if not result.notices:
        if _title_claims_retraction(result.paper_title):
            lines.append(f"🟠 **Needs review** — {_TITLE_RETRACTION_WARNING}.")
        else:
            lines.append(
                "🟢 **Clean** — Crossref reports no retraction, expression of "
                "concern, or correction notices on this DOI."
            )
        lines.append("")
        if result.paper_in_store:
            lines.append(
                f"Local paper ref (id={result.paper_ref_id}) marked as checked."
            )
        elif copied:
            lines.append(COPIED_NOTE)
        return "\n".join(lines) + "\n"

    lines.append(f"## {glyph} Overall: {label}")
    lines.append("")
    if result.applied_status is not None:
        lines.append(
            f"Dominant status applied to local ref: "
            f"`{result.applied_status}`. {_severity_action(overall)}"
        )
        lines.append("")

    # Group notices by severity, render in dominance order.
    by_sev: dict[Severity, list[Notice]] = {
        "blocker": [],
        "review": [],
        "note": [],
        "info": [],
    }
    for n in result.notices:
        by_sev[n.severity].append(n)

    severity_order: tuple[Severity, ...] = ("blocker", "review", "note", "info")
    for sev in severity_order:
        bucket = by_sev[sev]
        if not bucket:
            continue
        lines.append(
            f"### {_SEVERITY_GLYPH[sev]} {_SEVERITY_LABEL[sev]} ({len(bucket)})"
        )
        for n in bucket:
            lines.append(_format_notice_line(n))
        lines.append("")

    if result.cited_findings:
        lines.extend(_render_cited_findings_section(result.cited_findings))

    if result.paper_in_store:
        lines.append("---")
        lines.append(
            f"Persisted to local store: ref id={result.paper_ref_id}. "
            "Notice refs (when ingested) are addressable as `paper`."
        )
    elif copied:
        lines.append("---")
        lines.append(COPIED_NOTE)
    else:
        lines.append("---")
        lines.append(
            "Paper not in local store — report is informational only. "
            "Notice refs were not created; ingest the paper first to "
            "persist the retraction graph."
        )

    return "\n".join(lines) + "\n"


def render_exists(results: list[ProvenanceResult]) -> str:
    """Render the ``view='exists'`` compact existence check.

    Phase 5 / Step 4: cheap "is this DOI real?" output without any
    of the retraction / notice processing in the default view.
    One line per DOI, with a tick/cross glyph. Useful when an agent
    just wants to validate a list before doing real work with it.
    """
    if not results:
        return "_No DOIs to check._\n"

    ok = sum(1 for r in results if r.status == "ok")
    n = len(results)
    lines: list[str] = [f"# DOI existence check — {ok}/{n} resolve", ""]
    for r in results:
        prefix = _index_prefix(r)
        if r.status == "ok":
            title = f" — _{r.paper_title}_" if r.paper_title else ""
            lines.append(f"- ✓ {prefix}`{r.doi}`{title}")
        elif r.status == "unknown":
            lines.append(f"- ✗ {prefix}`{r.doi}` — unverified (not in Crossref)")
        elif r.status == "malformed":
            lines.append(f"- ✗ {prefix}`{r.doi}` — malformed")
        else:
            err = f" — {r.error}" if r.error else ""
            lines.append(f"- ⚠️ {prefix}`{r.doi}` — check failed{err}")
    return "\n".join(lines) + "\n"


def render_batch(
    results: list[ProvenanceResult], view: View = "default", *, copied: bool = False
) -> str:
    """Render a list of ``ProvenanceResult`` as one report.

    The default view emits a summary header followed by per-DOI
    sections grouped by severity. The ``blockers`` view drops 🟡/🟢
    entries entirely (keeps a count line so the user knows how many
    were suppressed). The ``json`` view emits a structured JSON
    document — handy when downstream tooling wants to apply its own
    severity rules without re-parsing markdown.

    Empty input → a short "nothing to check" stub. ``copied`` adds
    :data:`COPIED_NOTE` (the json view carries it as ``store_note``).
    """
    if view == "json":
        return _render_json(results, store_note=COPIED_NOTE if copied else None)

    if not results:
        return "# Provenance check\n\n_No DOIs to check._\n"

    bucketed = _bucket_by_severity(results)
    summary = _format_summary(results)

    lines: list[str] = []
    lines.append(f"# Provenance check — {len(results)} DOI{_pl(len(results))}")
    lines.append("")
    lines.append(summary)
    lines.append("")

    # Metadata mismatch — surface first, ahead of severity sections,
    # because a wrong-paper citation is the same hazard class as a
    # retraction (you can't ship with either). Only shown when at
    # least one result carries verification data with a mismatch.
    if view == "verify":
        mismatches = [r for r in results if r.has_metadata_mismatch]
        verified = [r for r in results if r.verification is not None]
        if verified:
            lines.append(
                f"_Metadata verification ran on {len(verified)}/{len(results)} "
                "entries._"
            )
            lines.append("")
        if mismatches:
            lines.append(f"## ⚠️ Metadata mismatch ({len(mismatches)})")
            lines.append("")
            for r in mismatches:
                lines.extend(_render_verification_block(r))
            lines.append("")

    visible_severities: tuple[_BucketKey, ...]
    if view == "blockers":
        visible_severities = ("blocker", "review")
        suppressed = (
            len(bucketed.get("note", []))
            + len(bucketed.get("info_clean", []))
            + len(bucketed.get("info_notice", []))
        )
        if suppressed:
            lines.append(
                f"_view='blockers' — {suppressed} entr"
                f"{'y' if suppressed == 1 else 'ies'} hidden (🟡/🟢)._"
            )
            lines.append("")
    else:
        visible_severities = ("blocker", "review", "note", "info_notice")

    for sev_key in visible_severities:
        entries = bucketed.get(sev_key, [])
        if not entries:
            continue
        glyph, label = _BUCKET_GLYPH_LABEL[sev_key]
        lines.append(f"## {glyph} {label} ({len(entries)})")
        lines.append("")
        for r in entries:
            lines.extend(_render_per_doi_block(r, sev_key))
        lines.append("")

    # Always surface unknown / malformed / check_failed at the bottom
    # so the user sees the coverage gap explicitly.
    for bad_key in ("unknown", "malformed", "check_failed"):
        entries = bucketed.get(bad_key, [])
        if not entries:
            continue
        glyph, label = _BUCKET_GLYPH_LABEL[bad_key]
        lines.append(f"## {glyph} {label} ({len(entries)})")
        lines.append("")
        for r in entries:
            note = ""
            if r.status == "check_failed" and r.error:
                note = f" — {r.error}"
            lines.append(f"- {_index_prefix(r)}`{r.doi}`{note}")
            # Phase 5: when candidate hints are present, list them
            # beneath the unknown DOI. ADVISORY ONLY — the supplied
            # DOI's status is still ``unknown``; we never silently
            # rewrite it. See plan § "Rejected: fuzzy DOI auto-resolution".
            if r.candidates:
                lines.extend(_render_candidate_hints(r.candidates))
        lines.append("")

    # Clean papers — single condensed line at the bottom of the
    # default view (don't show in blockers view; already suppressed).
    clean = bucketed.get("info_clean", [])
    if clean and view != "blockers":
        lines.append(f"## 🟢 Clean ({len(clean)})")
        lines.append("")
        for r in clean:
            title = f" — {r.paper_title}" if r.paper_title else ""
            lines.append(f"- {_index_prefix(r)}`{r.doi}`{title}")
        lines.append("")

    if copied:
        lines.append(COPIED_NOTE)
    return "\n".join(lines).rstrip() + "\n"


def _pl(n: int) -> str:
    return "s" if n != 1 else ""


# Bucket keys differ slightly from ``Severity`` because we split the
# ``info`` tier into "clean" (no notices at all) and "info_notice" (an
# informational notice exists, e.g. addendum) — the default view shows
# both but the headers and rendering differ.
_BucketKey = Literal[
    "blocker",
    "review",
    "note",
    "info_notice",
    "info_clean",
    "unknown",
    "malformed",
    "check_failed",
]


_BUCKET_GLYPH_LABEL: dict[str, tuple[str, str]] = {
    "blocker": ("🔴", "Blocker"),
    "review": ("🟠", "Review"),
    "note": ("🟡", "Correction"),
    "info_notice": ("🟢", "Informational notice"),
    "info_clean": ("🟢", "Clean"),
    "unknown": ("⚪", "Unverified DOI (not in Crossref)"),
    "malformed": ("⚪", "Malformed DOI"),
    "check_failed": ("⚠️", "Check failed (transport error)"),
}


def _bucket_by_severity(
    results: list[ProvenanceResult],
) -> dict[str, list[ProvenanceResult]]:
    """Group results by severity / status into buckets ready for rendering.

    Phase 4 wrinkle: a paper that's clean *itself* but cites a
    retracted or concerning work is promoted to the ``review``
    bucket. The hazard isn't on the citing paper, but the citing
    paper warrants human review — and the blockers view would
    otherwise hide it under ``info_clean``.
    """
    buckets: dict[str, list[ProvenanceResult]] = {}
    for r in results:
        if r.status == "malformed":
            key = "malformed"
        elif r.status == "unknown":
            key = "unknown"
        elif r.status == "check_failed":
            key = "check_failed"
        elif not r.notices and not r.cited_findings:
            # Same title-claims-retraction defensive check as the
            # single-DOI path (gr311334) — a "clean" result whose title
            # says otherwise gets promoted out of info_clean so it
            # doesn't render as a silent 🟢.
            key = "review" if _title_claims_retraction(r.paper_title) else "info_clean"
        elif not r.notices and r.cited_findings:
            # Promoted: clean paper, but cites contested work.
            key = "review"
        else:
            sev = r.overall_severity
            key = "info_notice" if sev == "info" else sev
        buckets.setdefault(key, []).append(r)
    return buckets


def _format_summary(results: list[ProvenanceResult]) -> str:
    """Single-line summary of the batch outcome."""
    counts = {
        "ok": sum(1 for r in results if r.status == "ok"),
        "unknown": sum(1 for r in results if r.status == "unknown"),
        "malformed": sum(1 for r in results if r.status == "malformed"),
        "check_failed": sum(1 for r in results if r.status == "check_failed"),
    }
    blockers = sum(1 for r in results if r.overall_severity == "blocker")
    review = sum(
        1
        for r in results
        if r.status == "ok"
        and (
            r.overall_severity == "review"
            # Title-claims-retraction promotion (gr311334) — no notices,
            # so overall_severity computes 'info', but the bucketer moves
            # these into the review section; keep the summary count honest.
            or (not r.notices and _title_claims_retraction(r.paper_title))
        )
    )
    corrections = sum(
        1 for r in results if r.status == "ok" and r.overall_severity == "note"
    )
    parts = [
        f"**{counts['ok']}/{len(results)}** resolved",
        f"🔴 {blockers}",
        f"🟠 {review}",
        f"🟡 {corrections}",
    ]
    if counts["unknown"]:
        parts.append(f"⚪ unknown: {counts['unknown']}")
    if counts["malformed"]:
        parts.append(f"⚪ malformed: {counts['malformed']}")
    if counts["check_failed"]:
        parts.append(f"⚠️ failed: {counts['check_failed']}")
    return " · ".join(parts)


def _render_verification_block(r: ProvenanceResult) -> list[str]:
    """Render the supplied-vs-Crossref diff for one result.

    Caller only invokes when ``r.verification is not None`` and the
    heuristic flagged it as a mismatch (see
    ``ProvenanceResult.has_metadata_mismatch``). Format is per-field:
    each row shows the *supplied* form and the *Crossref* form so the
    reader can decide whether it's a typo or a wrong-paper citation.
    """
    v = r.verification
    assert v is not None  # caller invariant
    lines: list[str] = []
    crossref_authors = _format_authors(r.paper_authors)
    crossref_summary = (
        f"_{r.paper_title or '(no title)'}"
        f"{' — ' + crossref_authors if r.paper_authors else ''}_"
    )
    lines.append(f"### {_index_prefix(r)}`{r.doi}`")
    lines.append(f"Crossref says: {crossref_summary}")
    lines.append("")
    # Title diff — show raw score + added/removed tokens
    if v.title_score is not None:
        lines.append(f"- **Title**: Jaccard score `{v.title_score:.2f}`")
        if v.title_supplied:
            lines.append(f"  - supplied: _{v.title_supplied}_")
        if v.title_crossref:
            lines.append(f"  - Crossref: _{v.title_crossref}_")
        if v.title_added_tokens:
            joined = ", ".join(f"`{t}`" for t in v.title_added_tokens[:8])
            extra = "…" if len(v.title_added_tokens) > 8 else ""
            lines.append(f"  - in Crossref but not supplied: {joined}{extra}")
        if v.title_removed_tokens:
            joined = ", ".join(f"`{t}`" for t in v.title_removed_tokens[:8])
            extra = "…" if len(v.title_removed_tokens) > 8 else ""
            lines.append(f"  - in supplied but not Crossref: {joined}{extra}")
    # First author diff
    if v.first_author_match is False:
        lines.append(
            f"- **First author**: mismatch — supplied "
            f"`{v.first_author_supplied}` vs Crossref "
            f"`{v.first_author_crossref}`"
        )
    elif v.first_author_match is True:
        lines.append(f"- **First author**: match (`{v.first_author_supplied}`)")
    # Year diff
    if v.year_match == "mismatch":
        lines.append(
            f"- **Year**: mismatch — supplied `{v.year_supplied}` "
            f"vs Crossref `{v.year_crossref}`"
        )
    elif v.year_match == "off_by_one":
        lines.append(
            f"- **Year**: off-by-one — supplied `{v.year_supplied}` "
            f"vs Crossref `{v.year_crossref}` (likely online-first vs print)"
        )
    lines.append("")
    return lines


def _index_prefix(r: ProvenanceResult) -> str:
    """Render the ``#N`` index prefix for a batch result.

    Phase 3.5: every batch result carries a 1-based ``input_index``
    matching its position in the original DOI list. Showing it
    inline gives the LLM (or human) a stable handle — "result #47"
    means input line 47, regardless of which severity bucket the
    renderer dropped it into. ``input_index=0`` (the
    single-DOI-not-in-batch sentinel) prints nothing, since the
    ambiguity it addresses doesn't exist there.
    """
    return f"**#{r.input_index}** · " if r.input_index else ""


def _render_candidate_hints(candidates: list[CandidateMatch]) -> list[str]:
    """Render Phase 5 candidate-DOI hints under an Unknown DOI bullet.

    Indented two spaces so they nest under the unknown DOI bullet.
    Each candidate shows the DOI, Crossref score, title, first author,
    year. The opening line names this as advisory — the report
    consumer is meant to read the candidates and decide, not to
    treat them as auto-applied fixes.
    """
    lines: list[str] = []
    lines.append(
        "  Possible matches from Crossref (advisory only — verify before using):"
    )
    for c in candidates:
        parts: list[str] = []
        parts.append(f"`{c.doi}`")
        if c.score is not None:
            parts.append(f"score {c.score:.1f}")
        if c.first_author:
            parts.append(c.first_author)
        if c.year is not None:
            parts.append(str(c.year))
        title = f" — _{c.title}_" if c.title else ""
        lines.append(f"    - {' · '.join(parts)}{title}")
    return lines


def _render_cited_findings_section(
    findings: list[TransitiveCiteFinding],
) -> list[str]:
    """Render the Phase 4 "Cites retracted/concerning work" section.

    Caller checks ``result.cited_findings`` is non-empty before
    invoking. We don't collapse the section into ``Blocker`` /
    ``Review`` because the *citing* paper isn't itself retracted —
    this is a distinct hazard class ("review needed; you've cited
    something contested").
    """
    lines: list[str] = []
    n = len(findings)
    lines.append(f"### 🟠 Cites retracted / concerning work ({n})")
    lines.append(
        "_The paper itself is clean, but it cites at least one "
        "work with a retraction or expression of concern. Read each "
        "cited paper and decide whether your argument depends on "
        "the contested claim._"
    )
    for f in findings:
        glyph = _SEVERITY_GLYPH[f.severity]
        year_str = f" {f.cited_year}" if f.cited_year else ""
        title_str = f.cited_title or "(no title)"
        lines.append(f"- {glyph} `{f.cited_doi}` — _{title_str}_{year_str}")
        if f.notice_doi:
            lines.append(f"  - notice DOI: `{f.notice_doi}`")
        if f.rw_reasons:
            shown = f.rw_reasons[:5]
            extra = (
                "" if len(f.rw_reasons) <= 5 else f" (+{len(f.rw_reasons) - 5} more)"
            )
            lines.append("  - **Reasons:** " + "; ".join(shown) + extra)
    lines.append("")
    return lines


def _render_per_doi_block(r: ProvenanceResult, bucket_key: str) -> list[str]:
    """Render one result inside a batch section (concise — not the full
    single-DOI template, which would explode the report at 250 DOIs)."""
    lines: list[str] = []
    title = r.paper_title or "(no title)"
    authors_str = _format_authors(r.paper_authors)
    year_str = f" {r.paper_year}" if r.paper_year else ""
    lines.append(f"### {_index_prefix(r)}`{r.doi}` — {authors_str}{year_str}")
    lines.append(f"_{title}_")
    if r.applied_status is not None:
        lines.append(
            f"- **Applied status**: `{r.applied_status}` (local ref id={r.paper_ref_id})"
        )
    for n in r.notices:
        # In blockers view, hide 🟡/🟢 sub-notices — but in default
        # view we want to show every notice attached to a parent
        # paper, even if the *overall* severity put it in a lower
        # bucket.
        if bucket_key in ("blocker", "review") and n.severity not in (
            "blocker",
            "review",
        ):
            continue
        lines.append(_format_notice_line(n))
    if not r.notices and _title_claims_retraction(r.paper_title):
        lines.append(f"- 🟠 {_TITLE_RETRACTION_WARNING}")
    # Phase 4 cited findings — compact form, one bullet per cited
    # retraction/EoC. Always shown when present, regardless of bucket;
    # a clean citing paper can have cited-findings, which is the
    # whole point of the transitive walk.
    for f in r.cited_findings:
        glyph = _SEVERITY_GLYPH[f.severity]
        lines.append(
            f"- {glyph} **cites retracted** `{f.cited_doi}` — "
            f"_{f.cited_title or '(no title)'}_"
        )
        if f.rw_reasons:
            shown = f.rw_reasons[:3]
            extra = (
                "" if len(f.rw_reasons) <= 3 else f" (+{len(f.rw_reasons) - 3} more)"
            )
            lines.append("  - " + "; ".join(shown) + extra)
    lines.append("")
    return lines


def _render_json(
    results: list[ProvenanceResult], *, store_note: str | None = None
) -> str:
    """Emit results as a JSON document.

    Schema is the obvious dataclass shape with datetime values
    rendered as ISO-8601 strings. ``ProvenanceResult.overall_severity``
    is included explicitly even though it's a computed property — it's
    the field downstream tooling actually wants.
    """

    def encode(obj: Any) -> Any:
        if isinstance(obj, datetime):
            return obj.isoformat()
        if hasattr(obj, "__dict__"):
            return obj.__dict__
        return str(obj)

    def result_to_dict(r: ProvenanceResult) -> dict[str, Any]:
        d = asdict(r)
        # Datetimes inside Notice objects need a manual pass — asdict
        # leaves them as datetime objects.
        for n in d.get("notices", []):
            nd = n.get("notice_date")
            if isinstance(nd, datetime):
                n["notice_date"] = nd.isoformat()
        d["overall_severity"] = r.overall_severity
        return d

    payload: dict[str, Any] = {
        "count": len(results),
        "results": [result_to_dict(r) for r in results],
    }
    if store_note is not None:
        payload["store_note"] = store_note
    return json.dumps(payload, indent=2, default=encode) + "\n"


__all__ = ["View", "render_batch", "render_exists", "render_single"]
