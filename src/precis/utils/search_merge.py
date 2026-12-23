"""Universal search-result merge primitive.

Two distinct search shapes share the same "rank, dedupe, label, render"
pipeline:

1. **Multi-source for one kind.** Patents merge a local DB leg
   (``store.search_chunks_fused``) with a remote OPS leg
   (``ops.search``). Each stream produces hits; local takes priority,
   remote augments, slugs already seen locally are dropped.

2. **Multi-kind, one source each.** Cross-kind search
   (``kind='paper,memory'`` or ``kind='*'``) fans out to each kind's
   ``search_hits`` method, then fuses the streams by rank.

This module factors that common shape out:

- :class:`SearchHit` — the small typed record every contributor
  emits.  Free of rendering concerns; carries enough metadata that
  the renderer can compose a uniform per-hit block.
- :func:`merge_and_render` — takes ``list[list[SearchHit]]`` and
  produces a ``Response``.  Two modes:

  - ``priority``: preserve incoming stream order; later streams
    only contribute hits whose ``dedupe_key`` is unseen.  Patent's
    local+remote behaviour.
  - ``rrf``: reciprocal rank fusion — each stream contributes
    ``1/(60+rank)`` to a per-document score, summed across
    streams.  Standard cross-source fusion; the right default for
    cross-kind merge where streams are equally trustworthy.

The renderer follows the format already in use for paper / patent
search so single-kind callers can drop in the primitive without
changing their UX.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

from precis import word_handle_session
from precis._result_budget import size_cell as _size_cell
from precis.handle_words import to_words2
from precis.response import Response
from precis.utils import handle_registry, search_trace
from precis.utils.search_header import format_search_headline
from precis.utils.text import clip

# Reciprocal-rank-fusion constant.  60 is the value Cormack et al.
# settled on as a robust default across IR benchmarks; precis uses
# the same constant for the lex+sem fusion inside
# ``store.search_chunks_fused`` so it's also the value agents
# implicitly already pay for.
_RRF_K: int = 60

# Floor for the min-max score normalization ``kind_priors`` opts into.
# A bare ``(score - lowest) / spread`` maps each stream's lowest hit to
# exactly 0, zeroing its whole RRF contribution: it ties at 0 with every
# other stream's last hit and a 2-hit stream keeps only one live hit.
# The floor keeps the bottom hit weak but ranked, so its rank position
# still orders it against other streams' bottom hits.
_RRF_SCORE_FLOOR: float = 0.05

# A document whose title contains the whole query as a phrase has its fused
# total multiplied by this. Adjacent ranks differ by ~1% of a total, so any
# factor above ~1.1 lifts such a hit over its stream-mates; 1.5 also lets
# it beat another stream's rank 1 without burying real multi-stream hits
# (a rank-1 + rank-1 document totals 2x a single rank-1).
_TITLE_PHRASE_FACTOR: float = 1.5

_WORD_RE = re.compile(r"\w+")


def _title_key(text: str) -> str:
    """Case/punctuation-insensitive word sequence, space-joined."""
    return " ".join(_WORD_RE.findall(text.casefold()))


def flag_title_matches(hits: list[SearchHit], query: str) -> list[SearchHit]:
    """Mark hits whose title *is* the query (``pinned``) or contains it as
    a whole-word phrase (``title_phrase``).

    Rank-only RRF cannot see that a rank-1 hit is an exact title hit while
    another stream's rank 1 is a semantic neighbour (gr495190). Matching
    ignores case and punctuation but not word boundaries: ``dogfood``
    matches "Dogfood run 3" and not "dogfooding".
    """
    nq = _title_key(query)
    if not nq:
        return hits
    out: list[SearchHit] = []
    for h in hits:
        nt = _title_key(h.title)
        if nt == nq:
            h = replace(h, pinned=True, title_phrase=True)
        elif f" {nq} " in f" {nt} ":
            h = replace(h, title_phrase=True)
        out.append(h)
    return out


# Multiplicative penalty applied to a document's fused RRF total,
# keyed by ``refs.retraction_status``. See docs/backlog/retraction-
# status-downstream.md item 1 for the policy this encodes:
#
# - ``retracted`` is HARD: sink it toward the bottom of the page, but
#   never exclude it — a retracted paper is frequently exactly what a
#   search is looking for (checking whether something was retracted),
#   and silent exclusion is indistinguishable from a broken index.
# - ``corrected`` / ``expression_of_concern`` are SOFT: the underlying
#   science is usually still sound, so only a mild nudge.
# - anything else (``None`` — the vast majority of the sparsely-
#   checked corpus) gets factor 1.0, i.e. no change at all. This is
#   the regression-risk case: an unchecked paper must rank exactly as
#   it did before this feature existed.
#
# Multiplicative, not additive: an RRF total is a sum of
# ``1/(60+rank)`` contributions, so its scale shrinks as rank worsens
# and grows with the number of streams a document appears in
# (roughly 0.008..0.016 per contributing stream, more streams ⇒
# bigger raw number). A fixed additive penalty would have to be
# calibrated against that shifting scale — too small and a retracted
# top-of-every-stream hit barely moves, too big and it starts
# clobbering the *relative* ordering of unrelated, non-retracted
# hits whose totals happen to sit near the penalty's magnitude.
# Scaling the total proportionally sidesteps that: the penalty is
# always "N% of this document's own fused relevance", so it demotes
# consistently regardless of how many streams voted for it.
_RETRACTION_SCORE_FACTOR: dict[str, float] = {
    "retracted": 0.02,
    "corrected": 0.85,
    "expression_of_concern": 0.85,
}

# Posture ranking lever, same mould and same reason as
# ``_RETRACTION_SCORE_FACTOR`` above — see docs/backlog/claim-layer-
# absent-from-cross-kind-search.md option 1. ``SearchHit.posture`` is a
# pre-rendered token (``FindingHandler._search_hit_posture`` is the sole
# producer, one closed vocabulary), and this parses the SAME string the
# renderer prefixes onto the summary cell rather than carrying a second
# field — the retraction precedent's own rule ("adds no column") applied
# to the ranking side too: no redundant enum, one string, two consumers.
#
# ``_POSTURE_VERIFIED_FACTOR`` is deliberately the smallest lever in this
# module (contrast the 0.02/0.85 retraction pair): with ~95% of hubs in
# prod carrying >=1 verdict (docs/backlog item, 2026-08-29 snapshot), an
# aggressive boost would turn every wildcard search into a claim list —
# the backlog item's own explicit "start conservative" instruction.
# ``_POSTURE_REFUTED_FACTOR`` can be much stronger (48 of 1552 hubs,
# 2026-08-29) without that risk, mirroring ``retracted``'s 0.02.
_POSTURE_REFUTED_PREFIX = "◆ refuted"
_POSTURE_VERIFIED_MARKER = "unopposed"
_POSTURE_REFUTED_FACTOR = 0.1
_POSTURE_VERIFIED_FACTOR = 1.1

# Human-facing one-line labels, keyed by ``refs.retraction_status``.
# Mirrors ``handlers/paper.py::_RETRACTION_LABELS`` (that module isn't
# imported here to avoid a handlers→utils dependency inversion; the
# two small dicts are cheap enough to keep in sync by hand).
_RETRACTION_LABELS: dict[str, str] = {
    "retracted": "RETRACTED",
    "corrected": "CORRECTED",
    "expression_of_concern": "EXPRESSION OF CONCERN",
}


def _retraction_note(status: str | None) -> str | None:
    """One-line ``⚠ LABEL`` annotation for a hit's retraction status.

    Returns ``None`` for the unset/unknown case so callers can `if
    note:` without a second lookup. Deliberately terse (no reason/date
    — that detail lives on the paper record itself) since this renders
    inline in a ranked list, not a dedicated banner.
    """
    if not status:
        return None
    label = _RETRACTION_LABELS.get(status.strip().lower())
    return f"⚠ {label}" if label else None


def _annotation_prefix(hit: SearchHit) -> str | None:
    """The combined ``⚠ RETRACTED``/``◆ …`` prefix for one hit, or
    ``None`` when neither annotation applies.

    A single hit can in principle carry both (a retracted paper is never
    a claim hub, but nothing enforces that at the type level) — space-
    joined so both survive rather than one silently overwriting the
    other. Shared by :func:`_render_toon_table` (summary-cell prefix)
    and :func:`_render_hit` (its own preview line) so the two renderers
    can never disagree about what a hit's annotation reads.
    """
    parts = [p for p in (_retraction_note(hit.retraction_status), hit.posture) if p]
    return " ".join(parts) if parts else None


_MergeMode = Literal["priority", "rrf"]


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One ranked search result, kind-agnostic.

    Producers (handlers, OPS clients, future MCP federations) emit
    these; the merge primitive renders them.  Free of any rendering
    concerns — strings the renderer cares about (header, preview,
    extra bib lines) are passed through verbatim, scores are pure
    numbers.

    Attributes:
        score: Raw relevance from the producer.  Higher = better —
            ALWAYS: the one cross-kind score convention (gr614312).
            A single-leg ``mode='semantic'`` store search returns
            cosine *distances* (smaller = better); producers must
            convert them to similarity at this boundary (``1 - d`` —
            ``block_hits_to_search_hits(score_is_distance=True)`` /
            :func:`distance_as_similarity`), otherwise
            :func:`_merge_rrf`'s ``-raw_max`` tie-break and any
            max-score sentinel cap invert.  For lexical/RRF results
            this is the original tsrank or fused score.  Used for
            *intra-stream* ordering and tie-breaks only — cross-stream
            fusion uses the rank position, not this number, so
            producers don't need to normalise scale.
        kind: Owning kind (``"paper"``, ``"patent"``, ``"memory"``).
            Surfaced as a per-hit label in cross-kind merges.
        slug: Citation handle for the underlying ref. ``None`` for
            kinds whose refs are numeric (``todo``, ``memory``, …);
            in that case the renderer falls back to ``"#{ref_id}"``.
        title: Display title — ref title or chunk heading.
        preview: One- or two-line excerpt; renderer trusts the
            producer to have already truncated and stripped.
        pos: Block position within the ref, when the hit is block-
            level.  ``None`` for ref-level hits (numeric kinds, the
            patent-handler list view, etc.).  Renders as
            ``slug~pos`` when set.
        reach: Optional source-stream label (``"local"``,
            ``"ops"``).  When set it appears in brackets after the
            handle; useful when one kind has multiple sources.  In
            cross-kind merges where ``reach`` is unset the kind
            itself is the label. (Vocabulary-compaction Stage D: named
            ``reach`` — the leg a hit came from — to keep the word
            ``source`` for provenance, "the artifact a datum comes
            from"; only patent/edgar's local-vs-remote search legs set
            this today.)
        extra_lines: Bib metadata that should appear between the
            title and the preview.  Used by patents (applicants,
            publication date) and papers (DOI, year) — kept as a
            tuple so each line is rendered verbatim and the
            primitive doesn't care about formatting.
        ref_id: Optional ref id, surfaced for numeric kinds whose
            refs have no slug (``todo``, ``memory``).  When set
            and ``slug`` is None the renderer prints
            ``#{ref_id}`` as the citation handle.
        dedupe_key: When set, hits sharing this key collapse into
            one in ``priority`` mode (later streams' duplicates
            drop) and contribute as one document in ``rrf`` mode
            (their RRF scores sum).  ``None`` disables dedup for
            this hit; useful when the producer can't compute a
            stable cross-source identifier.
    """

    score: float
    kind: str
    title: str
    preview: str
    slug: str | None = None
    pos: int | None = None
    reach: str | None = None
    extra_lines: tuple[str, ...] = ()
    ref_id: int | None = None
    dedupe_key: str | None = None
    # Optional fields for the cross-kind TOON shape. Producers populate
    # when they have a meaningful per-hit summary distinct from
    # ``title`` (e.g. a paper hit's block excerpt vs. its paper title);
    # the renderer falls back to deriving from ``title`` when unset.
    # See ``_render_toon_table``.
    summary: str | None = None
    remaining_words: int | None = None
    # Per-hit keyword list (canonical lower-case forms from
    # ``chunks.keywords``). Block-level handlers populate via
    # ``block_hits_to_search_hits`` reading ``block.keywords``; ref-level
    # handlers can populate from their own keyword surface. Empty tuple
    # means "no keywords for this hit" — surfaced as an empty cell in
    # ``view='keywords'``. See :func:`_render_keywords_table`.
    keywords: tuple[str, ...] = ()
    # the computed universal handle for this hit's chunk (or
    # ref) — ``<type-code><chunk_id|ref_id>`` (e.g. ``pc40``, ``me5``).
    # Preferred over the legacy ``slug~pos`` / ``#ref_id`` form by the
    # renderers. None for a kind with no handle code.
    uhandle: str | None = None
    # ``refs.retraction_status`` verbatim (``"retracted"`` /
    # ``"corrected"`` / ``"expression_of_concern"`` / ``None``).
    # Populated from the Ref producers already have on hand — no new
    # store query. Drives two things downstream: :func:`_merge_rrf`
    # applies a severity-scaled multiplicative penalty
    # (``_RETRACTION_SCORE_FACTOR``) so a retracted hit sinks without
    # being excluded, and :func:`_render_hit` /
    # :func:`_render_toon_table` surface a ``⚠`` annotation so the
    # downrank is never mistaken for a missing/broken result. ``None``
    # (the overwhelming majority — checking is opt-in and sparse) is a
    # complete no-op on both paths.
    retraction_status: str | None = None
    # Terse pre-rendered claim-hub posture token (``"◆ 4✓ unopposed"`` /
    # ``"◆ refuted"`` / ``"◆ disputed"`` / ``"◆ unverified"``), ``None``
    # for every non-finding hit and every finding hit that isn't a live
    # claim hub. The one field the claim-layer-in-cross-kind-search design (shipped 2026-09-19) option 1 specifies — no ``state``/``support``/
    # ``flags`` columns in the cross-kind merge (see that item's "why the
    # flag is set" section for why a naive flag flip would have been
    # wrong). Read by :func:`_merge_rrf` (the ranking lever,
    # ``_POSTURE_REFUTED_FACTOR``/``_POSTURE_VERIFIED_FACTOR``) and by
    # :func:`_render_toon_table`/:func:`_render_hit` (the summary-cell /
    # preview prefix), both keyed off this exact string — see those
    # constants' docstring for why a second field wasn't added instead.
    posture: str | None = None
    # Identity match — the query *names* this hit (an exact paper title,
    # set by ``PaperHandler.search_hits``' title introducer). ``rrf``
    # mode ranks pinned documents ahead of every fused total: RRF weighs
    # each stream's rank 1 the same, so a named paper otherwise ties
    # with ~30 other kinds' top hits and falls off the page.
    pinned: bool = False
    # The query appears in the title as a whole-word phrase (set by
    # :func:`flag_title_matches`). ``rrf`` mode multiplies the document's
    # fused total by ``_TITLE_PHRASE_FACTOR`` — rank-only fusion gives a
    # title that *contains* the query no more weight than a semantic
    # neighbour at the same rank.
    title_phrase: bool = False
    # Pre-rendered tag chips for the hit's ref (``[STATUS:done]
    # [planning] +2 more`` — :func:`precis.utils.tag_chips.chips_for`,
    # gr520321). Producers populate from ``tag_chips.chips_bulk``; the
    # merge renders it verbatim — ``_render_hit`` on the ``##`` line,
    # ``_render_toon_table`` as a column only when any hit carries one.
    tags: str = ""
    # Complete producer-owned projections for hits outside the legacy ref store.
    record_tags: tuple[str, ...] | None = None
    link_counts: dict[tuple[str, str], int] | None = None
    # Stored byte size of the fetchable thing the row names — the
    # chunk's ``octet_length(text)`` for block hits, the ref's summed
    # body bytes for ref-level hits. Rendered via
    # :func:`precis._result_budget.size_cell` (shows only at ≥1 kB).
    # ``None`` when the producer has no cheap size source — never fetch
    # a body just to fill this.
    n_bytes: int | None = None

    @property
    def handle(self) -> str:
        """Citation handle for the renderer.

        ``slug~pos`` when both are present; ``slug`` for ref-level
        hits with a slug; ``#{ref_id}`` for numeric refs; ``"?"``
        as the last-resort fallback so the renderer never crashes
        on a malformed hit.
        """
        if self.slug:
            return f"{self.slug}~{self.pos}" if self.pos is not None else self.slug
        if self.ref_id is not None:
            return f"#{self.ref_id}"
        return "?"


_OutputShape = Literal["markdown", "toon", "keywords"]


def merge_and_render(
    streams: list[list[SearchHit]],
    *,
    page_size: int,
    query: str | None = None,
    header_noun: str = "match",
    mode: _MergeMode = "priority",
    show_label: bool = True,
    empty_body: str | None = None,
    output_shape: _OutputShape = "markdown",
    link_summary: dict[int, dict[tuple[str, str], int]] | None = None,
    kind_priors: dict[str, float] | None = None,
    row_suffix_for: Callable[[SearchHit], str] | None = None,
) -> Response:
    """Merge ranked ``SearchHit`` streams into a single rendered Response.

    Args:
        streams: One list of hits per producer.  Each inner list is
            assumed already sorted best-first.  Empty streams are
            allowed and skipped.
        page_size: Cap on rendered hits.  Applied after merge + dedup.
        query: Optional query string echoed in the header
            (``# N matches for 'foo'``).
        header_noun: Singular form of what's being counted.
            ``"match"`` for cross-kind merges; ``"patent hit"`` for
            patents; etc.  Pluralised by
            :func:`precis.utils.search_header.format_search_headline`.
        mode: How streams combine.

            - ``"priority"`` (default): hits emitted in stream
              order; for each stream we drop hits whose
              ``dedupe_key`` was already seen.  Reproduces patent's
              "local first, then remote, dedupe by docdb id"
              behaviour.
            - ``"rrf"``: reciprocal-rank fusion. Each hit gets
              ``1/(60+rank_in_stream)``; duplicate ``dedupe_key``s
              across streams sum.  Hits without a ``dedupe_key``
              are treated as singletons.  Result sorted by total
              RRF score desc, ties broken by best raw ``score``.
        kind_priors: Opt in to min-max normalization within each stream and
            weight each RRF contribution by its normalized score and kind
            prior. Normalized scores are floored at
            :data:`_RRF_SCORE_FLOOR` so a stream's lowest hit keeps a
            live, rank-ordered contribution. Constant streams receive a
            normalized score of 1.
        show_label: Whether to emit the ``[reach-or-kind]`` label
            after the citation handle.  ``False`` for single-kind
            single-source merges that don't need the marker.
        empty_body: Override message when every stream is empty
            (or every hit got dedup'd away).  Defaults to
            ``"no <header_noun> matches"``.
        link_summary: Batch ``{ref_id: {(direction, relation):
            count}}`` map (see ``Store.link_rel_summary_for_refs``),
            used only by the ``output_shape="toon"`` renderer to
            populate the ``links`` column.  Ignored by the markdown
            and keywords shapes.
        row_suffix_for: Optional per-hit suffix appended to the row's
            ``## N.`` header line (e.g. ``" · created 2026-11-14"`` —
            the dated source-search window, gr592952). ``None`` (the
            default) leaves every row byte-identical to before.

    Returns:
        ``Response`` whose body is the rendered merge.  Cost is
        always ``None`` — cost-tracking is the producers' job, not
        the renderer's.
    """
    merged: list[SearchHit]
    if mode == "priority":
        merged = _merge_priority(streams)
    elif mode == "rrf":
        merged = _merge_rrf(streams, kind_priors=kind_priors)
    else:  # pragma: no cover — Literal type guards this
        raise ValueError(f"unknown merge mode: {mode!r}")

    if not merged:
        body = empty_body or _empty_body(header_noun, query)
        return Response(body=body, result_count=0)

    for rank, hit in enumerate(merged, 1):
        handle = (
            hit.uhandle
            or handle_registry.try_format(hit.kind, hit.ref_id)
            or hit.handle
        )
        search_trace.owner(handle, hit.kind, hit.ref_id)
        search_trace.observe(handle, fused_rank=rank)
    rendered = merged[:page_size]
    search_trace.page(
        [
            hit.uhandle
            or handle_registry.try_format(hit.kind, hit.ref_id)
            or hit.handle
            for hit in rendered
        ],
        rendered=True,
    )
    total_pre_cap = len(merged)

    # ``format_search_headline`` requires a concrete query string.
    # ``query=None`` is supported on the empty-body path only — when
    # we reach the renderer we always have hits, and the empty
    # string is a defensible fallback for the rare wildcard /
    # browse-all caller that omitted the query.
    lines = [
        format_search_headline(
            n_returned=len(rendered),
            total=total_pre_cap,
            noun=header_noun,
            query=query or "",
        )
    ]
    if output_shape == "toon":
        lines.append(_render_toon_table(rendered, link_summary=link_summary))
    elif output_shape == "keywords":
        lines.append(_render_keywords_table(rendered))
    else:
        for i, hit in enumerate(rendered, 1):
            suffix = row_suffix_for(hit) if row_suffix_for is not None else ""
            lines.append(_render_hit(i, hit, show_label=show_label, suffix=suffix))
    return Response(
        body="\n".join(lines),
        result_count=len(rendered),
        result_ids=[int(h.ref_id) for h in rendered if h.ref_id is not None],
    )


# ---------------------------------------------------------------------------
# Merge strategies
# ---------------------------------------------------------------------------


def _merge_priority(streams: list[list[SearchHit]]) -> list[SearchHit]:
    """Concatenate streams in order; drop ``dedupe_key`` collisions across
    streams while preserving every hit within a single stream.

    Cross-stream dedup is the point — patent's local stream emits N
    block-level hits per ref (all sharing the docdb-slug
    ``dedupe_key`` when the producer asks for ref-level dedupe),
    and the remote OPS stream contributes one hit per ref keyed on
    the same docdb id.  We want every local block to render, but
    the remote duplicate to drop — so dedupe is applied at the
    **stream boundary**, not within a single stream.
    """
    seen: set[str] = set()
    out: list[SearchHit] = []
    for stream in streams:
        local_keys_this_stream: set[str] = set()
        for hit in stream:
            key = hit.dedupe_key
            if key is not None and key in seen:
                continue
            out.append(hit)
            if key is not None:
                local_keys_this_stream.add(key)
        seen.update(local_keys_this_stream)
    return out


def ranked_page(
    streams: list[list[SearchHit]], *, offset: int, limit: int
) -> tuple[list[SearchHit], bool]:
    """Fuse the visible streams and take one page after deduplication."""
    ordered = _merge_rrf(streams)
    end = offset + limit
    return ordered[offset:end], len(ordered) > end


def _merge_rrf(
    streams: list[list[SearchHit]], *, kind_priors: dict[str, float] | None = None
) -> list[SearchHit]:
    """Reciprocal-rank fusion across streams.

    Each hit contributes ``1/(60+rank)`` to its document's total.
    Documents are identified by ``dedupe_key`` when set, else by
    object identity (every such hit is its own document).

    With ``kind_priors``, each contribution is additionally weighted by
    the hit's score min-max-normalized within its own stream (floored at
    :data:`_RRF_SCORE_FLOOR` — a stream's lowest hit stays weak but
    rank-ordered instead of zeroing out) and by its kind's prior, so a
    kind whose raw scores use a different scale cannot drown smaller
    kinds, and down-weighted domains only lead when the query names
    them.

    Returns hits sorted by total RRF score desc, ties broken by
    raw ``score`` desc — which is only a *correct* bigger-is-better
    tie-break because producers normalise semantic-mode cosine
    distances to similarity at the ``SearchHit`` boundary
    (:func:`scores_are_distances` / :func:`distance_as_similarity`,
    gr614312).  We return one ``SearchHit`` per document
    — the first one encountered when iterating streams in order
    — so consumers see consistent metadata.

    Retracted / corrected / EoC documents get their *total*
    multiplied by :data:`_RETRACTION_SCORE_FACTOR` after fusion (see
    that constant's docstring for why multiplicative) — applied once
    per document using the representative hit's
    ``retraction_status``, not per-stream-contribution, so a paper
    that surfaces across multiple streams is penalised exactly once.

    A claim hub's ``posture`` gets the same one-per-document treatment:
    ``_POSTURE_REFUTED_FACTOR`` sinks a refuted hub, ``_POSTURE_VERIFIED_
    FACTOR`` gives a modest boost to a verified-and-unopposed one, and a
    ``disputed``/``unverified`` posture (or ``None``) is a no-op — a
    contested claim is what a drafting agent most needs to see, so it
    stays at its unpenalised rank rather than being buried alongside a
    refuted one.
    """
    # group_id is either the dedupe_key string or a synthetic
    # ``"_:{stream}:{idx}"`` token for hits without a key. Using a
    # tuple as the dict key would work too, but strings keep the
    # ordering stable across Python versions.
    totals: dict[str, float] = {}
    raw_max: dict[str, float] = {}
    representatives: dict[str, SearchHit] = {}
    insertion_order: dict[str, int] = {}

    for stream_idx, stream in enumerate(streams):
        if not stream:
            continue
        lowest = min(hit.score for hit in stream)
        spread = max(hit.score for hit in stream) - lowest
        for rank, hit in enumerate(stream, 1):
            key = hit.dedupe_key or f"_:{stream_idx}:{rank}"
            contribution = 1.0 / (_RRF_K + rank)
            score = hit.score
            if kind_priors is not None:
                # Min-max scale into [floor, 1]: the floor keeps the
                # lowest hit's rank live (see ``_RRF_SCORE_FLOOR``).
                norm = (score - lowest) / spread if spread else 1.0
                score = _RRF_SCORE_FLOOR + (1.0 - _RRF_SCORE_FLOOR) * norm
                contribution *= score * kind_priors.get(hit.kind, 1.0)
            totals[key] = totals.get(key, 0.0) + contribution
            raw_max[key] = max(raw_max.get(key, -math.inf), score)
            if key not in representatives:
                representatives[key] = hit
                insertion_order[key] = len(insertion_order)

    for key, hit in representatives.items():
        status = (hit.retraction_status or "").strip().lower()
        factor = _RETRACTION_SCORE_FACTOR.get(status)
        if factor is not None:
            totals[key] *= factor
        if hit.title_phrase:
            totals[key] *= _TITLE_PHRASE_FACTOR
        posture = hit.posture or ""
        if posture.startswith(_POSTURE_REFUTED_PREFIX):
            totals[key] *= _POSTURE_REFUTED_FACTOR
        elif _POSTURE_VERIFIED_MARKER in posture:
            totals[key] *= _POSTURE_VERIFIED_FACTOR

    # Pinned (identity-match) documents first, then RRF total desc,
    # ties by raw score desc, then insertion order for determinism.
    pinned: set[str] = set()
    for stream_idx, stream in enumerate(streams):
        for rank, hit in enumerate(stream, 1):
            if hit.pinned:
                pinned.add(hit.dedupe_key or f"_:{stream_idx}:{rank}")

    def _sort_key(k: str) -> tuple[bool, float, float, int]:
        return (k not in pinned, -totals[k], -raw_max[k], insertion_order[k])

    return [representatives[k] for k in sorted(totals, key=_sort_key)]


# ---------------------------------------------------------------------------
# Per-hit rendering
# ---------------------------------------------------------------------------


_TOON_SUMMARY_MAX_CHARS = 180
_TOON_SENTENCE_TERMINATORS = (". ", "! ", "? ")


# Passive labels for inbound links in search results.
_INVERSE_REL: dict[str, str] = {
    "related-to": "related-to",
    "cites": "cited by",
    "refutes": "refuted by",
    "supersedes": "superseded by",
    "supports": "supported by",
    "contradicts": "contradicted by",
    "cited-by": "cites",
    "retracted-by": "retracts",
}


def salient_link_label(
    rel_counts: dict[tuple[str, str], int],
) -> tuple[int, str | None]:
    """Pick the (total link count, salient relation label) pair for a hit.

    ``rel_counts`` is one ref's slice of
    ``Store.link_rel_summary_for_refs`` — ``{(direction, relation):
    count}``. ``total`` is the sum across every direction/relation.

    Label choice: an inbound ``cites`` edge (someone cites this ref) is
    always the headline — "cited" — regardless of what else is linked,
    since it's the strongest cross-kind signal a search result can
    carry. Otherwise pick the highest-count relation that isn't the
    generic ``related-to`` catch-all (ties broken by ``(-count, dir,
    relation)`` for determinism) and render it: outbound uses the
    relation slug as-is, inbound uses the passive/inverse short form
    (``_INVERSE_REL``, falling back to ``<-<relation>`` when the
    inverse isn't known). ``None`` when every entry is ``related-to``
    (or ``rel_counts`` is empty) — the cell just shows the count.
    """
    total = sum(rel_counts.values())
    if rel_counts.get(("in", "cites"), 0) > 0:
        return total, "cited"

    candidates = [
        (direction, relation, count)
        for (direction, relation), count in rel_counts.items()
        if relation != "related-to"
    ]
    if not candidates:
        return total, None

    candidates.sort(key=lambda c: (-c[2], c[0], c[1]))
    direction, relation, _count = candidates[0]
    if direction == "out":
        label = relation
    else:
        label = _INVERSE_REL.get(relation, f"<-{relation}")
    return total, label


def _derive_toon_summary(hit: SearchHit) -> tuple[str, int]:
    """Pick the (summary, remaining_words) cell pair for a hit.

    Explicit ``hit.summary`` / ``hit.remaining_words`` win when set.
    Otherwise derive from ``title`` the same way the per-kind TOON
    list view does: first sentence within budget, hard-cut + ellipsis
    as last resort, remaining_words counts the trimmed tail.
    """
    if hit.summary is not None:
        rw = hit.remaining_words if hit.remaining_words is not None else 0
        return hit.summary, rw

    body = hit.title or ""
    if not body:
        return "", 0
    first_line, sep, rest = body.partition("\n")
    first_line = first_line.rstrip()
    if sep and len(first_line) <= _TOON_SUMMARY_MAX_CHARS:
        return first_line, len(rest.split())
    head = body[:_TOON_SUMMARY_MAX_CHARS]
    cut = -1
    for term in _TOON_SENTENCE_TERMINATORS:
        idx = head.rfind(term)
        if idx > cut:
            cut = idx
    if cut > 0:
        summary = body[: cut + 1].rstrip()
        tail = body[cut + 1 :]
        return summary, len(tail.split())
    if len(body) > _TOON_SUMMARY_MAX_CHARS:
        summary = body[:_TOON_SUMMARY_MAX_CHARS].rstrip() + "…"
        return summary, len(body[_TOON_SUMMARY_MAX_CHARS:].split())
    return body.rstrip(), 0


def _render_toon_table(
    hits: list[SearchHit],
    *,
    link_summary: dict[int, dict[tuple[str, str], int]] | None = None,
) -> str:
    """Render cross-kind hits as one TOON table.

    Columns: ``id | summary | remaining_words | links``. No ``kind``
    column — ``id`` carries it: the universal handle when the hit was
    backfilled with one, else a kind-qualified fallback
    (``kind:slug~pos`` / ``kind:slug`` / ``kind:ref_id``) so the kind
    is never lost even without a handle. (The per-kind hit-count
    breakdown line the caller prepends already says which kinds ran —
    dropping the column from every row loses no information.)

    A ``word`` column (the ref's two-word spoken handle) is added after
    ``id`` while the session's word-handle switch is on — the opt-in
    voice affordance (gr674040); off, the schema is byte-for-byte what
    callers always saw.

    ``links`` is populated from ``link_summary`` — a batch
    ``{ref_id: {(direction, relation): count}}`` map, one query per
    page (see ``Store.link_rel_summary_for_refs``) — rendered via
    :func:`salient_link_label` as ``"{total} · {label}"`` (or bare
    ``total`` with no salient relation, or empty when zero/unknown).
    Per-hit age still isn't populated here — that's a per-kind list-
    view concern, not this cross-kind table's.
    """
    from precis.format import render_agent_table

    # The tags column exists only when some hit carries chips — an
    # all-empty column is a per-row token tax for the common case.
    any_tags = any(h.tags for h in hits)
    any_size = any(h.n_bytes is not None and h.n_bytes >= 1024 for h in hits)
    words_on = word_handle_session.enabled()
    rows: list[dict[str, str]] = []
    for hit in hits:
        summary, remaining_words = _derive_toon_summary(hit)
        prefix = _annotation_prefix(hit)
        if prefix:
            # Prefix rather than a dedicated column: the flag is rare
            # (most refs are unchecked) so a column would render an
            # empty cell on ~every row — pure token waste for the
            # common case. The handle/id cell stays untouched
            # (agents paste it verbatim into get()); the summary cell
            # is prose already, so a prefix reads naturally there. Same
            # rule for ``posture`` (:func:`_annotation_prefix`) — a claim
            # hub's posture is exactly as sparse in a mixed-kind result
            # page as retraction status is corpus-wide.
            summary = f"{prefix} — {summary}" if summary else prefix
        if hit.uhandle:
            ident = hit.uhandle  # universal handle when backfilled
        elif hit.slug:
            ident = (
                f"{hit.kind}:{hit.slug}~{hit.pos}"
                if hit.pos is not None
                else f"{hit.kind}:{hit.slug}"
            )
        elif hit.ref_id is not None:
            # Numeric-ref kinds whose producer didn't backfill ``uhandle``
            # (``_body_search_hits``): format the universal handle here so
            # the cell is paste-able into ``get()``; ``kind:ref_id`` stays
            # the last resort for kinds with no registered code.
            ident = (
                handle_registry.try_format(hit.kind, hit.ref_id, chunk=False)
                or f"{hit.kind}:{hit.ref_id}"
            )
        else:
            ident = "?"
        word_cell = ""
        if words_on and hit.ref_id is not None:
            word_cell = to_words2(hit.ref_id)
        links_cell = ""
        rel_counts = hit.link_counts
        if rel_counts is None and link_summary is not None and hit.ref_id is not None:
            rel_counts = link_summary.get(hit.ref_id)
        if rel_counts is not None:
            total, label = salient_link_label(rel_counts)
            if total:
                links_cell = f"{total} · {label}" if label else str(total)
        rows.append(
            {
                "id": ident,
                **({"word": word_cell} if words_on else {}),
                "summary": summary,
                "remaining_words": str(remaining_words),
                "links": links_cell,
                **({"tags": hit.tags} if any_tags else {}),
                **({"size": _size_cell(hit.n_bytes or 0)} if any_size else {}),
            }
        )
    schema = [
        "id",
        *(["word"] if words_on else []),
        "summary",
        "remaining_words",
        "links",
    ]
    if any_tags:
        schema.append("tags")
    if any_size:
        schema.append("size")
    return render_agent_table(rows, schema=schema)


def _render_keywords_table(hits: list[SearchHit]) -> str:
    """Render hits as a compact ``id | kind | keywords`` TOON table.

    Designed for the ``view='keywords'`` cross-kind discovery shape —
    one row per hit, no preview text. Keywords come from
    ``SearchHit.keywords`` (populated by ``block_hits_to_search_hits``
    from each block's ``chunks.keywords`` array). Hits with no
    keywords still appear so the agent sees the ref exists; the
    ``keywords`` cell is empty for those rows.

    Token economy: ~6 chars per keyword + the row scaffolding. A
    50-hit page comes in at well under a quarter of the equivalent
    markdown-preview shape. Built for "what topics span the corpus"
    LLM scans where the bodies don't matter yet.
    """
    from precis.format import render_agent_table

    any_size = any(h.n_bytes is not None and h.n_bytes >= 1024 for h in hits)
    rows: list[dict[str, str]] = []
    for hit in hits:
        if hit.uhandle:
            ident = hit.uhandle  # universal handle when backfilled
        elif hit.slug:
            ident = f"{hit.slug}~{hit.pos}" if hit.pos is not None else hit.slug
        elif hit.ref_id is not None:
            # Same ``uhandle``-less numeric-ref case as the toon table:
            # a bare ``12`` can't be pasted into ``get()``; the formatted
            # handle can. Bare int stays the last resort.
            ident = handle_registry.try_format(
                hit.kind, hit.ref_id, chunk=False
            ) or str(hit.ref_id)
        else:
            ident = "?"
        rows.append(
            {
                "id": ident,
                "kind": hit.kind,
                "keywords": ", ".join(hit.keywords) if hit.keywords else "",
                **({"size": _size_cell(hit.n_bytes or 0)} if any_size else {}),
            }
        )
    schema = ["id", "kind", "keywords"]
    if any_size:
        schema.append("size")
    return render_agent_table(rows, schema=schema)


def _render_hit(
    rank: int, hit: SearchHit, *, show_label: bool, suffix: str = ""
) -> str:
    label = ""
    if show_label:
        marker = hit.reach or hit.kind
        if marker:
            label = f"  [{marker}]"
    # emit the universal handle when known, else the legacy
    # slug~pos / ref_id form (still resolves on input; un-backfilled rows).
    ident = hit.uhandle or hit.handle
    tag_suffix = f"  {hit.tags}" if hit.tags else ""
    size = _size_cell(hit.n_bytes or 0)
    size_suffix = f" · {size}" if size else ""
    parts = [f"\n## {rank}. {ident}{label}{tag_suffix}{size_suffix}{suffix}"]
    if hit.title:
        # Display clip only — ``hit.title`` itself stays whole for
        # title-phrase ranking and TOON summaries; a title that is the
        # query (perplexity tiers) would otherwise flood the merged
        # results page (gr625863).
        parts.append(f"_{clip(hit.title)}_")
    prefix = _annotation_prefix(hit)
    if prefix:
        parts.append(prefix)
    parts.extend(hit.extra_lines)
    if hit.preview:
        parts.append(hit.preview)
    return "\n".join(parts)


def _empty_body(header_noun: str, query: str | None) -> str:
    if query:
        return f"no {header_noun} matches for {query!r}"
    return f"no {header_noun} matches"


# ---------------------------------------------------------------------------
# Convenience adapters used by handlers
# ---------------------------------------------------------------------------


def scores_are_distances(mode: str | None, query_vec: Any) -> bool:
    """True when a ``search_chunks(mode=…)`` call scored in cosine
    *distance* — smaller = better — instead of a bigger-is-better score.

    Only the single-leg ``mode='semantic'`` dispatcher branch
    (``Store.chunks.search_chunks_semantic``) returns distances, and only
    when the vector leg actually ran: with ``query_vec=None`` the same
    call silently falls back to lexical ts_rank (bigger-is-better), so
    callers must evaluate this *after* their query-vector resolution,
    never from ``mode`` alone. Multi-leg ``search_chunks_multi`` /
    ``search_chunks_across_kinds`` always return RRF scores — including
    under ``mode='semantic'`` — so broad/across-kinds callers leave the
    flag off entirely. (gr614312.)
    """
    return (mode or "").strip().lower() == "semantic" and query_vec is not None


def distance_as_similarity(score: float) -> float:
    """Cosine distance → ``1 - d`` similarity, the bigger-is-better score
    the ``SearchHit.score`` convention requires (gr614312)."""
    return 1.0 - float(score)


def block_hits_to_search_hits(
    triples: list[tuple[Any, Any, float]],
    *,
    kind: str,
    reach: str | None = None,
    excerpt: int = 200,
    extra_lines_for: Any = None,
    dedupe_by_handle: bool = True,
    ref_level_dedupe: bool = False,
    score_is_distance: bool = False,
) -> list[SearchHit]:
    """Adapt ``(block, ref, score)`` rows from the store into ``SearchHit``s.

    Used by paper / patent / oracle / markdown / conv block-level
    searches where the store returns ``list[tuple[Block, Ref, float]]``.

    Args:
        triples: Output of ``store.search_chunks_fused`` /
            ``store.search_chunks_lexical`` /
            ``store.search_chunks_semantic``.
        kind: Owning kind, used as the per-hit label fallback.
        reach: Optional override for the per-hit ``reach`` field
            — set this when the producer is one of multiple
            sources within a kind (e.g. patent's ``"local"`` /
            ``"ops"`` legs).
        excerpt: Max characters of block text to surface as the
            preview.  Truncation appends an ellipsis; matches the
            existing per-handler behaviour.
        extra_lines_for: Optional ``(block, ref) -> tuple[str, ...]``
            callable that emits per-hit bib metadata.  ``None``
            means "no extras".  Kept as a callable so producers
            can pull from ``ref.meta`` without this module having
            to know the schema.
        dedupe_by_handle: When ``True`` (default) the per-block
            handle (``kind:slug~pos``) becomes the ``dedupe_key``
            so the same block doesn't appear twice across streams.
            Disable when handles aren't stable across streams.
        ref_level_dedupe: When ``True`` the ``dedupe_key`` collapses
            to ``kind:slug`` (no ``pos``), so multiple block-level
            hits from the same ref share one identity.  Used when
            this stream merges with a stream that only knows the
            ref (e.g. patent's local block hits merging with OPS
            remote hits keyed on DOCDB id) — without this collapse
            the per-ref dedup the merge needs can't fire because
            every local block has a different ``slug~pos`` key.
        score_is_distance: Set ``True`` when ``triples`` carry cosine
            *distance* scores — a single-leg ``mode='semantic'``
            ``search_chunks`` result (smaller = better). Each score is
            converted via :func:`distance_as_similarity` so the emitted
            ``SearchHit.score`` honours the bigger-is-better convention
            documented on the field (gr614312). Compute the flag with
            :func:`scores_are_distances` *after* query-vector
            resolution — ``mode='semantic'`` with ``query_vec=None``
            actually ran the lexical leg, whose ts_rank must NOT be
            converted.
    """
    out: list[SearchHit] = []
    for block, ref, score in triples:
        text = (getattr(block, "text", None) or "").strip()
        preview = text if len(text) <= excerpt else text[: excerpt - 1].rstrip() + "…"
        slug = getattr(ref, "slug", None)
        pos = getattr(block, "ord", None)
        extras: tuple[str, ...] = ()
        if extra_lines_for is not None:
            try:
                extras = tuple(extra_lines_for(block, ref))
            except Exception:
                extras = ()
        dedupe = None
        if dedupe_by_handle and slug is not None:
            if ref_level_dedupe or pos is None:
                dedupe = f"{kind}:{slug}"
            else:
                dedupe = f"{kind}:{slug}~{pos}"
        kw = getattr(block, "keywords", None) or ()
        out.append(
            SearchHit(
                score=(
                    distance_as_similarity(score) if score_is_distance else float(score)
                ),
                kind=kind,
                title=getattr(ref, "title", "") or "",
                preview=preview,
                slug=slug,
                pos=pos,
                reach=reach,
                extra_lines=extras,
                ref_id=getattr(ref, "id", None),
                dedupe_key=dedupe,
                keywords=tuple(kw) if kw else (),
                # the chunk handle is computed from
                # ``(kind, chunk_id)`` — ``block.id`` is the chunk_id.
                uhandle=handle_registry.try_format(
                    kind, getattr(block, "id", None), chunk=True
                ),
                # ``getattr`` — most producers pass a real ``Ref``
                # (always carries the column, ``None`` when unchecked),
                # but the block-level fakes used in some tests don't.
                retraction_status=getattr(ref, "retraction_status", None),
                # the row names the chunk handle — its stored text is
                # already loaded, so its byte size is free.
                n_bytes=len(text.encode("utf-8")),
            )
        )
    return out


def ref_hits_to_search_hits(
    pairs: list[tuple[Any, float]],
    *,
    kind: str,
    reach: str | None = None,
    preview_for: Any = None,
    excerpt: int = 140,
    posture_for: Any = None,
) -> list[SearchHit]:
    """Adapt ``(ref, rank)`` rows into ``SearchHit``s.

    For ref-level lexical search (``store.search_refs_lexical``)
    used by numeric kinds (todo/memory/gripe/anki) and the oracle
    title-only search.

    Args:
        pairs: Output of ``store.search_refs_lexical``.
        kind: Owning kind.
        reach: Optional source-stream label.
        preview_for: Optional ``(ref) -> str`` callable for the
            preview text.  Defaults to a truncated ref title.
        excerpt: Truncation cap for the default title-based preview.
        posture_for: Optional ``(ref) -> str | None`` callable populating
            :attr:`SearchHit.posture` (``FindingHandler.search_hits`` is
            the only caller today). ``None`` — the default for every
            other producer — leaves the field unset, exactly like
            omitting ``retraction_status``.
    """
    out: list[SearchHit] = []
    for ref, rank in pairs:
        title = getattr(ref, "title", "") or ""
        if preview_for is not None:
            try:
                preview = preview_for(ref) or ""
            except Exception:
                preview = title
        else:
            preview = (
                title if len(title) <= excerpt else title[: excerpt - 1].rstrip() + "…"
            )
        slug = getattr(ref, "slug", None)
        ref_id = getattr(ref, "id", None)
        # Dedupe keyed on the canonical handle: "kind:slug" or "kind:#id"
        # so cross-stream merges of the same ref collapse.
        if slug is not None:
            dedupe = f"{kind}:{slug}"
        elif ref_id is not None:
            dedupe = f"{kind}:#{ref_id}"
        else:
            dedupe = None
        posture: str | None = None
        if posture_for is not None:
            try:
                posture = posture_for(ref)
            except Exception:
                posture = None
        out.append(
            SearchHit(
                score=float(rank),
                kind=kind,
                title=title,
                preview=preview,
                slug=slug,
                pos=None,
                reach=reach,
                ref_id=ref_id,
                dedupe_key=dedupe,
                # the record handle is computed from
                # ``(kind, ref_id)``.
                uhandle=handle_registry.try_format(kind, ref_id, chunk=False),
                retraction_status=getattr(ref, "retraction_status", None),
                posture=posture,
            )
        )
    return out
