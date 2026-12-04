"""Collaborators for ``PaperHandler.search()``.

Split out of the former ~600-line ``search()`` method (OPEN-ITEMS
"Refactor handlers/paper.py::search()"). Three seams, matching how the
method actually branches:

- :class:`BylineSearch` — the ``title=`` / ``author=`` record lookup
  (paper-level rows, not body-block hits).
- :class:`FusedBlockSearch` — parameter validation + the single-leg /
  broad (``queries=``/``answers=``/``per_paper=``) block retrieval,
  producing a :class:`BlockSearchResult`.
- :class:`PaperSearchResultRenderer` — renders a ``BlockSearchResult``
  into the final agent-facing :class:`~precis.response.Response`
  (empty-hits DOI-aware guidance, headline + TOON table, steering
  trailer).

The ``good=True`` deep-search campaign is its own module
(:mod:`precis.handlers._good_search`) — already a thin ``submit_*``
function rather than a stateful search, so it isn't duplicated here;
``PaperHandler.search()`` calls it directly.

Each class takes only the slice of context it needs (``store`` /
``embedder`` / ``kind``) rather than the whole handler, so each is
independently testable without a full ``Hub`` fixture. Imported lazily
from ``paper.py`` (mirroring the existing lazy import of
``submit_good_search``) so this module can import paper.py's shared
helpers (``_maybe_resolve_doi``, ``_DOI_RE``, ``_suggest_paper_slugs``,
…) without a circular top-level import.

Retraction status is handled entirely in this module, not the store:
``refs.retraction_status`` is already selected on every ``Ref`` row, so
:func:`_apply_retraction_downrank` (called from
:meth:`FusedBlockSearch.run`) re-sorts the already-fetched hits
in-process, and :func:`_retraction_flag` (used by
:class:`PaperSearchResultRenderer`) turns it into a row annotation.
See those functions' docstrings for the severity split and the
multiplicative-penalty reasoning.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from precis._result_budget import size_cell
from precis.errors import BadInput, NotFound
from precis.format import render_agent_table
from precis.handlers._exclude_closure import resolve_exclude_paper_ids
from precis.handlers._paper_format import _format_authors
from precis.handlers._paper_text import _chunk_keywords_or_caption, _scrub_block_text
from precis.handlers._slug_ref_shared import resolve_live_slug_ref
from precis.mcpd.verbcall import render_verb
from precis.response import Response
from precis.store import SEMANTIC_DISTANCE_FLOOR, Tag
from precis.store._chunks_ops import _or_retry
from precis.utils import handle_registry
from precis.utils.embed_query import (
    query_vec_for,
    record_query_vector,
    semantic_unavailable_upstream,
)
from precis.utils.next_block import render_next_section
from precis.utils.search_header import format_search_headline
from precis.utils.search_merge import distance_as_similarity, scores_are_distances
from precis.utils.title_views import title_md, title_md_clip

if TYPE_CHECKING:
    from precis.store.store import Store

#: Shared with the other module-local ``logging.getLogger`` call sites in
#: this file (``_embed_query_batch`` / ``_inject_title_matches``) — same
#: channel, so an operator filtering on it sees every paper-search
#: diagnostic together.
_log = logging.getLogger("precis.handlers.paper")

#: Broad-retrieval fan-out cap: ``queries=`` and ``answers=`` each accept
#: at most this many entries. Mirrored at the MCP boundary
#: (``tools/core.py``) — the handler re-checks because the agentic tier
#: calls it directly, bypassing the MCP surface. Also re-exported so
#: ``PaperHandler.search()`` can apply the same cap before dispatching
#: here (the ``good=True`` deep-search leg shares the same limit).
_BROAD_LEG_CAP = 8

#: Ceiling on the paper-search "N of K" count scan (gr796551): past this many
#: matching chunks the header drops K instead of scanning the whole universe.
_COUNT_CAP = 5000

# Multiplicative penalty applied to a hit's fused ``score`` (the
# store's ts_rank/cosine-distance blend), keyed by
# ``refs.retraction_status``. The severity split mirrors
# ``precis.export.retraction.SOFT_STATUSES`` (keep the two in step):
# hard downrank for
# ``retracted`` (never excluded — a retracted paper is
# often exactly what a search is looking for; silent exclusion would
# be indistinguishable from a broken index), mild for the soft
# statuses (``corrected`` / ``expression_of_concern`` — the science is
# usually still sound). ``None`` — the vast majority of the sparsely-
# checked corpus — maps to no entry, i.e. factor 1.0 via ``.get(...,
# 1.0)``: a completely unaffected sort order, which is the regression
# risk this feature must not touch.
#
# Multiplicative rather than additive: ``score`` here is a raw
# ts_rank/distance blend whose scale is query-dependent (a specific
# multi-term lexical hit can score an order of magnitude higher than
# a loose semantic-only match) — the same reasoning
# ``search_merge._merge_rrf`` uses for its RRF totals. A fixed
# additive penalty tuned for one query's scale would either vanish
# against a strong hit or blow away the ranking of unrelated hits on
# a weak one; scaling proportionally to the hit's own score keeps the
# penalty "N% of this hit's relevance" regardless of scale.
_RETRACTION_SCORE_FACTOR: dict[str, float] = {
    "retracted": 0.02,
    "corrected": 0.85,
    "expression_of_concern": 0.85,
}

#: One-line ``⚠`` labels for the paper-search TOON row annotation —
#: mirrors ``search_merge._RETRACTION_LABELS`` / ``paper.py``'s own
#: ``_RETRACTION_LABELS``. Kept local (not imported) for the same
#: reason ``search_merge.py`` keeps its own copy: three tiny
#: string constants aren't worth a cross-module dependency.
_RETRACTION_LABELS: dict[str, str] = {
    "retracted": "RETRACTED",
    "corrected": "CORRECTED",
    "expression_of_concern": "EXPRESSION OF CONCERN",
}


def refuse_diagnostic_queries(view: str, queries: list[str] | None) -> None:
    """Paper diagnostics render ingest state and cannot apply ranked legs."""
    if queries and any(
        isinstance(leg, str) and leg.strip() not in ("", "*") for leg in queries
    ):
        raise BadInput(
            f"queries= cannot filter paper search view={view!r}",
            next="drop queries= for diagnostics, or drop view= for ranked paper search",
        )


def _retraction_flag(ref: Any) -> str:
    """``⚠ LABEL`` prefix for a hit's TOON row, ``""`` when unset.

    ``""`` for the common (unchecked) case so the caller can splice
    it in unconditionally without an ``if``.
    """
    status = (getattr(ref, "retraction_status", None) or "").strip().lower()
    label = _RETRACTION_LABELS.get(status)
    return f"⚠ {label}" if label else ""


def _title_match_line(ref: Any) -> tuple[str, str]:
    """One callout line for a paper whose *title* matched the query.

    ``pa2928 [held] — Ashish Vaswani et al. (2017). Attention is All you
    Need`` — the paper *record*, addressed by its ``pa`` handle, so a
    caller who typed a title reads the answer off the first line instead
    of inferring it from a promoted chunk row's keywords.

    Carries the same ``⚠`` retraction annotation the table rows get — a
    callout that promotes a paper above its own hit row must not be the
    one place the notice goes missing.
    """
    handle = (
        handle_registry.try_format(ref.kind, ref.id)
        or getattr(ref, "slug", None)
        or f"{ref.kind}:{ref.id}"
    )
    authors = _format_authors(ref.authors) or "(authors unknown)"
    year = ref.year if ref.year is not None else "n.d."
    title = title_md(ref.title) if ref.title else "(untitled)"
    held = "held" if getattr(ref, "pdf_sha256", None) is not None else "want"
    flag = _retraction_flag(ref)
    suffix = f"  {flag}" if flag else ""
    return str(handle), f"{handle} [{held}] — {authors} ({year}). {title}{suffix}"


def _render_title_callout(
    matches: list[tuple[str, str]], *, label: str = "Title match"
) -> str:
    """The ``Title match:`` block that precedes the block-hit table.

    ``label`` overrides the leading word for a callout populated by a
    different promotion source than title similarity — see the
    bare-DOI short-circuit in :meth:`FusedBlockSearch.run`, which
    reuses this exact mechanism (the callout + the "record is here"
    guarantee) but names the match by DOI, not title.
    """
    if not matches:
        return ""
    head = f"{label} — the paper record" + ("s" if len(matches) > 1 else "") + ":"
    return "\n\n" + head + "\n" + "\n".join(f"  {ln}" for _h, ln in matches)


def _representative_block_for_ref(store: Store, rid: int) -> Any | None:
    """The paper's title/abstract card, falling back to its first body chunk.

    Shared by the title-similarity introducer
    (:meth:`FusedBlockSearch._inject_title_matches`) and the bare-DOI
    short-circuit — both need "some readable block for a ref we
    already know the id of" to render a promoted hit row alongside
    the record callout. ``None`` when the ref has no chunks at all
    (a bare stub, or a card-only ref whose card lookup also misses).

    Prefers ``card_combined`` (``ord=-1``) over the first body chunk
    (gr244679): a publisher PDF's ``pos=0`` chunk is frequently
    boilerplate ("Google hereby grants permission to reproduce the
    tables and figures…" for the Transformer paper), so a title-match
    promotion rendered an unrecognizable table row even though the
    callout above it already names the paper. The card is built from
    title + authors + abstract, so it's always legible. Falls back to
    the previous ``pos=0``-or-``pos=-1``-then-first-body-chunk
    behavior when the ref has no card (most non-``paper`` kinds don't
    mint one) — the ``pos=-1`` re-check there is now redundant with
    the card lookup above but kept as a harmless belt-and-braces for a
    ref whose ``ord=-1`` row isn't a card for some reason.
    """
    card = store.chunks.get_chunk(rid, pos=-1)
    if card is not None:
        return card
    block = store.chunks.get_chunk(rid, pos=0)
    if block is None:
        body = store.chunks.list_chunks_for_ref(rid)
        block = body[0] if body else None
    return block


def _apply_retraction_downrank(
    hits: list[tuple[Any, Any, float]],
) -> list[tuple[Any, Any, float]]:
    """Stable-resort ``(block, ref, score)`` triples so a retracted /
    corrected / EoC paper ranks appropriately below an otherwise-
    equivalent clean hit — without excluding it (see the module-level
    ``_RETRACTION_SCORE_FACTOR`` docstring for the policy + the
    multiplicative-vs-additive reasoning).

    ``hits`` arrives already sorted best-first by the store's fused
    rank; Python's ``sorted`` is stable, so hits sharing a penalized
    score (the overwhelming majority — everything with
    ``retraction_status IS NULL`` keeps factor 1.0) retain their
    incoming relative order exactly. That's what makes this a no-op
    on the sparse-coverage common case rather than a full re-rank.

    Called *before* the title-introducer promotion
    (:meth:`FusedBlockSearch._inject_title_matches`), which stamps a
    ``float('inf')`` sentinel score — multiplying infinity by a
    fractional factor is still infinity, so running this pass after
    injection would silently fail to downrank an injected retracted
    title match. Running before keeps the two passes independent.

    Scores must already be bigger-is-better here: a single-leg
    ``mode='semantic'`` page arrives as cosine DISTANCE (smaller =
    better), which the descending ``-(score * factor)`` sort used to
    rank farthest-first (gr613850). ``FusedBlockSearch.run`` now
    converts distances to similarity (``1 - d``) at the boundary —
    the same one cross-kind ``SearchHit.score`` convention as
    ``search_merge`` (gr614312) — so this function keeps a single
    descending path for every mode.
    """
    if not hits:
        return hits

    def _factor(ref: Any) -> float:
        status = (getattr(ref, "retraction_status", None) or "").strip().lower()
        return _RETRACTION_SCORE_FACTOR.get(status, 1.0)

    return sorted(hits, key=lambda triple: -(triple[2] * _factor(triple[1])))


def _coerce_search_year(value: int | str | None, param: str) -> int | None:
    """Validate an ``after=`` / ``before=`` publish-year bound.

    Returns ``None`` when unset, else an int in 1500..2100. A
    non-integer or out-of-range value raises :class:`BadInput` at the
    agent boundary (the store-side guard in ``_chunks_ops`` re-checks).
    Year-grained because the corpus stores ``refs.year``, not full
    dates; a ``'2019-03'`` string keeps only the leading year via int().
    """
    if value is None:
        return None
    raw = str(value).strip().split("-", 1)[0]  # tolerate 'YYYY-MM' → 'YYYY'
    try:
        iv = int(raw)
    except ValueError:
        raise BadInput(
            f"{param}= must be a 4-digit year, got {value!r}",
            next='search {"t": "paper", "q": "…", "after": 2019, "before": 2023}',
        ) from None
    if not (1500 <= iv <= 2100):
        raise BadInput(
            f"{param}={iv} out of plausible range (1500..2100)",
            next='search {"t": "paper", "q": "…", "after": 2019, "before": 2023}',
        )
    return iv


def _normalise_exclude_slug(raw: str, *, store: Store) -> str | None:
    """Coerce one ``exclude=`` entry to a bare paper slug.

    The exclude list is coarse-only (ref-level): ``wang2020state`` and
    ``wang2020state~38`` both drop every block of the paper. We
    therefore strip any chunk selector or view path the caller may
    have copy-pasted from a hit handle, then DOI-resolve so
    ``exclude=['10.1111/jnc.13915']`` is equivalent to passing the
    matching slug.

    Returns ``None`` when the input is empty / whitespace / unresolvable
    DOI — the caller silently drops nones so a stale slug in the
    exclude list never poisons the whole search call.
    """
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    # an exclude entry copied from a hit is now a universal handle
    # (``pa5`` / ``pc40``). Resolve it to the owning paper slug (ref-level,
    # coarse) so ``exclude=['pc40']`` drops that paper's blocks.
    if handle_registry.parse(cleaned) is not None:
        resolved_handle = store.resolve_handle(cleaned)
        return resolved_handle.public_id if resolved_handle is not None else None
    # Coarse-only: trim the first ``~`` (chunk selector) or ``/``
    # (view path). DOI-form ids carry ``/`` in the suffix, but
    # _maybe_resolve_doi runs first and replaces the whole DOI with
    # a bare slug, so by the time we reach the split there's no DOI
    # ``/`` to confuse with a view path.
    from precis.handlers.paper import _maybe_resolve_doi

    try:
        resolved = _maybe_resolve_doi(store, cleaned)
    except Exception:
        # Unknown DOI raises NotFound from _maybe_resolve_doi; treat
        # the same as a stale slug in the exclude list — silent drop.
        return None
    for sep in ("~", "/"):
        if sep in resolved:
            resolved = resolved.split(sep, 1)[0]
    resolved = resolved.strip()
    return resolved or None


def _dedup_card_hits(
    hits: list[tuple[Any, Any, float]],
) -> list[tuple[Any, Any, float]]:
    """Drop a paper's synthetic ``card_*`` hit when a body block of the
    same paper is also on the page.

    Paper search opts ``card_combined`` into the legs so a title / meta
    query can surface a paper that has no matching body block. But when
    a real (quotable) body block of that paper *also* matched, the card
    is redundant noise — the body block is the better hit. So a card
    hit survives only for refs that have no body hit in this page; for
    refs with both, the card is dropped and ordering is otherwise
    preserved.
    """
    body_ref_ids = {
        ref.id
        for block, ref, _score in hits
        if not block.chunk_kind.startswith("card_")
    }
    return [
        (block, ref, score)
        for block, ref, score in hits
        if not (block.chunk_kind.startswith("card_") and ref.id in body_ref_ids)
    ]


def _embed_query_batch(
    embedder: Any | None, texts: list[str], mode: str | None = None
) -> list[list[float]]:
    """Embed several search texts in ONE batch call, degrading to ``[]``.

    Broad retrieval embeds ``q`` + up to 8 rephrasings + up to 8 HyDE
    answers; one ``embed(texts)`` round trip replaces up to 17 serial
    ``embed_one`` calls (each of which would pay its own failure /
    timeout). The degrade contract mirrors
    :func:`precis.utils.embed_query.query_vec_for`: a missing embedder,
    or a failing one under the default/hybrid mode, returns ``[]`` — the
    caller runs lexical-only, logged at WARNING with the traceback. An
    explicit ``mode='semantic'`` with a wired-but-failing embedder raises
    :class:`~precis.errors.Upstream` instead (gripe #254606: silent zero
    hits read as "no matches in the corpus") — via the same
    :func:`~precis.utils.embed_query.semantic_unavailable_upstream`
    helper :func:`~precis.utils.embed_query.query_vec_for` uses, so the
    two doors can't drift.
    """
    import logging

    log = logging.getLogger("precis.handlers.paper")

    if embedder is None or not texts:
        return []
    try:
        vecs = embedder.embed(texts)
    except Exception as exc:
        log.warning(
            "broad search: batch embed failed for %d texts",
            len(texts),
            exc_info=True,
        )
        if (mode or "").strip().lower() == "semantic":
            raise semantic_unavailable_upstream(exc) from exc
        return []
    vectors = [v for v in vecs if v is not None]
    if vectors:
        record_query_vector()
    return vectors


def _hint_args_suffix(args: dict[str, Any], kwargs: dict[str, Any]) -> str:
    """Render preserved filter state as a ``search(...)``-call suffix.

    One ``args={…}`` dict — the slim MCP schema's form for anything not
    a declared verb kwarg (the cohort's ``unread``/``ingested_*``/
    ``id_*``/``min_quartile`` keys and the broad legs'
    ``queries=``/``answers=``/``per_paper=`` all ride it; two ``args=``
    dicts in one call would be ambiguous for a literal-paste agent, so
    callers merge extras into ``args`` first) — followed by the
    declared kwargs as ``k=v`` pairs.
    """
    suffix = f", args={args!r}" if args else ""
    return suffix + "".join(f", {k}={v!r}" for k, v in kwargs.items())


@dataclass
class BylineSearch:
    """``title=`` / ``author=`` paper-level lookup — record rows, not
    body-block hits.

    Answers the block path's two weak spots: an exact-title query
    dives below content-dense bodies of *other* papers, and a bare
    author query surfaces those papers' bibliography lines instead of
    the paper itself (the combined card dilutes the byline). Matches
    ``refs.title`` (trigram + FTS) / ``refs.authors`` (jsonb) directly,
    held copies first, and returns each paper's handle + a one-line
    citation + a one-tap ``view='bibtex'`` path.
    """

    store: Store

    def run(
        self,
        *,
        field: str,
        q: str,
        page: int,
        page_size: int,
        kind: str,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
        min_quartile: str | None = None,
        cohort_label: str | None = None,
        echo_args: dict[str, Any] | None = None,
        echo_kwargs: dict[str, Any] | None = None,
        scope_note: str | None = None,
    ) -> Response:
        offset = max(0, (int(page) - 1) * int(page_size))
        # Probe one past the page so the has-more trailer is exact.
        want = offset + page_size + 1
        if field == "title":
            ids = self.store.find_papers_by_title(
                kind=kind,
                q=q,
                limit=want,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
            )
        else:
            ids = self.store.find_papers_by_author(
                kind=kind,
                q=q,
                limit=want,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
            )
        has_more = len(ids) > offset + page_size
        page_ids = ids[offset : offset + page_size]

        if not page_ids:
            body = f"no paper matches {field}={q!r}"
            if cohort_label:
                body += f" in the filtered cohort ({cohort_label})"
            elif min_quartile:
                body += f" in the min_quartile={min_quartile} venue cohort"
            fallback: list[tuple[str, str]] = [
                (
                    f"{render_verb('search', 'paper', q=q)}",
                    "fall back to full-text search across paper bodies",
                ),
            ]
            if field == "title":
                fallback.append(
                    (
                        f"{render_verb('put', 'paper', title=q)}",
                        "request the paper if the library doesn't hold it yet",
                    )
                )
            return Response(body=body + render_next_section(fallback))

        refs_map = self.store.fetch_refs_by_ids(page_ids)
        ref_sizes = self.store.chunks.body_byte_counts(page_ids)
        rows: list[dict[str, str]] = []
        for rid in page_ids:
            ref = refs_map.get(rid)
            if ref is None:
                continue
            handle = (
                handle_registry.try_format(ref.kind, ref.id)
                or ref.slug
                or f"paper:{rid}"
            )
            authors = _format_authors(ref.authors) or "(authors unknown)"
            year = ref.year if ref.year is not None else "n.d."
            title_disp = title_md(ref.title) if ref.title else "(untitled)"
            rows.append(
                {
                    "handle": handle,
                    "held": "held" if ref.pdf_sha256 is not None else "want",
                    "citation": f"{authors} ({year}). {title_disp}",
                    "size": size_cell(ref_sizes.get(rid, 0)),
                }
            )

        head = format_search_headline(
            n_returned=len(rows),
            total=None,
            noun="paper",
            query=f"{field}={q!r}",
        )
        table = render_agent_table(rows, schema=["handle", "held", "citation", "size"])
        body = head + "\n\n" + table

        top = rows[0]["handle"]
        nav: list[tuple[str, str]] = [
            (
                f"{render_verb('get', None, id=str(top), view='bibtex')}",
                "cite it — BibTeX (also view='ris' / 'endnote')",
            ),
            (
                f"{render_verb('get', 'paper', id=str(top), view='toc')}",
                "open the paper — the TOC reading entry point",
            ),
        ]
        if has_more:
            # The verb refuses ``page=`` (gr530420, gr634204), so "next
            # page" is not offerable — raising ``page_size`` is the one
            # honest continuation, re-running the same deterministic
            # ranking with a wider window. Echo every active filter
            # (``echo_args``/``echo_kwargs``, built by the handler's
            # byline door): a follow-up that dropped the cohort —
            # ``unread``/ingest bounds/id bounds/``min_quartile``/tags —
            # would silently widen to papers the call never asked about
            # (gr653528 review). ``min_quartile`` rides ``echo_args``
            # like the rest. The doubling clamps at the 100-row search
            # cap (tools/core.py refuses above it); nothing is offered
            # once the window is at the cap (page_size=100).
            if page_size < 100:
                cont_args = {field: q, **(echo_args or {})}
                cont_kwargs = dict(echo_kwargs or {})
                cont_kwargs["page_size"] = min(100, page_size * 2)
                note = "see more matching papers (raise page_size)"
                if scope_note:
                    note += f" — {scope_note}"
                nav.append(
                    (
                        f"{render_verb('search', 'paper', args=cont_args, **cont_kwargs)}",
                        note,
                    )
                )
        return Response(body=body + render_next_section(nav))


@dataclass
class BlockSearchResult:
    """Everything :class:`PaperSearchResultRenderer` needs to render a page.

    Populated by :meth:`FusedBlockSearch.run`. ``hits`` is empty when
    nothing matched — the renderer's job, not this class's, to turn
    that into the DOI-aware "no matches" guidance.
    """

    kind: str
    q: str
    page: int
    page_size: int
    scope: str | None
    hits: list[tuple[Any, Any, float]]
    year_notice: str
    broad: bool
    #: ``True`` when the fused candidate list extended past this page's
    #: slice (probed via limit+1). In chunk mode this is the broad-mode
    #: more-hint signal; in ``unique_per='paper'`` mode it is the
    #: paper-level "more beyond this page" signal (the probe runs on the
    #: per-paper-collapsed list, so it is exact at paper granularity).
    broad_has_more: bool
    #: ``'paper'`` — one row per ref (best surviving hit + a ``more``
    #: count of that ref's additional pool hits); ``'chunk'`` — the
    #: per-hit row shape. Resolved upstream (``PaperHandler.search``
    #: implies ``'chunk'`` when ``scope=`` is set or ``mode='verbatim'``).
    unique_per: str = "chunk"
    #: Per-ref fused-pool hit counts (``unique_per='paper'`` only) — the
    #: row's ``more`` column: additional hits beyond the one shown.
    #: Pool-bounded, not corpus-exact — see
    #: ``ChunkStore.search_chunks_multi(ref_counts_out=…)``.
    paper_ref_counts: dict[int, int] = field(default_factory=dict)
    #: Distinct refs matched (paper mode's honest "of M" denominator),
    #: ``None`` when the executed mode has no countable universe
    #: (``semantic``, or multi-leg broad retrieval) — same rule as
    #: ``total`` below.
    paper_total: int | None = None
    #: Preserve an explicit retrieval mode in same-search hints. None
    #: retains the caller's implicit hybrid default, not a new mode choice.
    mode: str | None = None
    #: Non-broad-only more-hint fallback (gr311338): ``True`` when a
    #: single-leg search over-fetched one row past ``page_size`` — the
    #: honest "more beyond this page" signal for a mode (``semantic``)
    #: whose ``total`` is ``None``. Ignored when ``total`` is set (the
    #: renderer prefers the exact count there).
    single_page_has_more: bool = False
    #: gr340059 — ``\n\n⚠ …`` note naming any ``exclude=`` entry that
    #: parsed as a well-formed handle but didn't resolve to a live ref.
    #: Empty string when every entry resolved (or none were dead
    #: handles — a stale bare slug still degrades silently, see
    #: ``_exclude_closure``). Same append-at-every-branch wiring as
    #: ``year_notice``.
    exclude_notice: str = ""
    extra_queries: list[str] = field(default_factory=list)
    hyde_answers: list[str] = field(default_factory=list)
    per_paper_cap: int | None = None
    total: int | None = None
    #: One line per near-exact *title* match ("pa2928 — Vaswani et al.
    #: (2017). Attention is All you Need"), rendered above the block
    #: table. See :meth:`FusedBlockSearch._inject_title_matches`.
    title_matches: list[tuple[str, str]] = field(default_factory=list)
    #: ``True`` when ``title_matches`` was populated by the bare-DOI
    #: short-circuit (gr244678) rather than title similarity — the
    #: renderer swaps the callout's leading word ("DOI match" instead
    #: of "Title match") accordingly. See
    #: :meth:`FusedBlockSearch.run`'s DOI short-circuit block.
    doi_match: bool = False
    #: Set whenever ``q`` is bare-DOI-shaped (``_DOI_RE`` full match)
    #: AND ``store.find_paper_slug_by_doi`` resolved it — to the
    #: resolved paper's display handle — regardless of whether the
    #: short-circuit above actually ran (it may have been skipped for
    #: an extra filter like ``scope=``). Belt-and-braces for the
    #: empty-hits renderer branch (gr244678 fix 2): a DOI that
    #: resolves but still lands here with zero hits (e.g. the
    #: resolved paper has no readable chunk) must say the paper
    #: exists and name it, never "not in the local corpus".
    doi_resolved_id: str | None = None
    #: ``True`` when the DOI resolved but the resolved ref failed the
    #: call's ref-level filters (the dispatch-resolved include/exclude
    #: cohort, ``has_body``, tag exclusions — see the scope probe in
    #: :meth:`FusedBlockSearch.run`). The empty-hits branch then says
    #: "the filters excluded it", not "no matching block" — naming the
    #: real reason the paper the caller asked for didn't return
    #: (gr653528 review).
    doi_scope_filtered: bool = False
    #: Stored body bytes per ref — one bulk ``octet_length`` read in
    #: ``FusedBlockSearch.run`` (the only leg holding ``store``), keyed
    #: by ref_id. The renderer's ``size`` column reads this for
    #: whole-paper rows; chunk rows size off their already-loaded text.
    ref_sizes: dict[int, int] = field(default_factory=dict)
    #: The spellable cohort constraints the follow-up ``search(...)``
    #: hints re-issue verbatim (gr653528 review): the ``args={…}``
    #: keys — ``unread``/``ingested_after``/``ingested_before``/
    #: ``id_min``/``id_max``/``min_quartile``/``serves``/``stamp``/
    #: ``linked_from``/``lacks``/``has_fulltext``/``record_type``/
    #: ``chunk_kind`` — and the declared-kwarg half (``tags``/
    #: ``exclude``/``after``/``before``) as ``cohort_kwargs``. Built by
    #: ``PaperHandler.search``; ``FusedBlockSearch.run`` passes them
    #: through untouched. A hint that dropped them would silently widen
    #: to papers the call never asked for — read papers on an
    #: ``unread`` retro sweep, out-of-window landings on a daily one.
    cohort_args: dict[str, Any] = field(default_factory=dict)
    cohort_kwargs: dict[str, Any] = field(default_factory=dict)
    #: Set when the call's cohort included dispatch-injected id channels
    #: (``cited=``/``uncited=``/``hubbed=`` resolve to id lists before
    #: the handler sees them — no ``args=`` spelling survives to
    #: re-issue). The renderer appends it to a same-search hint's
    #: description so the caller re-adds the scope by hand — the
    #: read-state listing's ``injected_scope`` discipline.
    cohort_note: str | None = None


@dataclass
class FusedBlockSearch:
    """Validation + retrieval for the block-hit search path.

    Resolves ``scope=`` / ``exclude=`` / ``tags=`` / ``after=``/
    ``before=`` into store-level filters, then runs either the plain
    single-query lex+sem search or (when ``queries=``/``answers=``/
    ``per_paper=`` are given) the broad RRF fusion across every
    reformulation + HyDE leg. The title-match record callout and the
    year-omitted notice run here too — both are retrieval-shaping,
    not presentation. Title rows are never promoted onto the table
    here (gr681157); promotion survives only on
    ``PaperHandler.search_hits``.
    """

    store: Store
    embedder: Any
    kind: str

    def _inject_title_matches(
        self,
        hits: list[Any],
        *,
        q: str,
        kind: str,
        page_size: int,
        promote_rows: bool = True,
        include_ref_ids: list[int] | None = None,
        exclude_ref_ids: list[int] | None = None,
    ) -> tuple[list[Any], list[tuple[str, str]], set[int]]:
        """Find near-exact title matches for a record callout and optional promotion.

        Full-text stop-word stripping can bury an exact-title query’s paper.
        Trigram matching on the raw title supplies record callout lines even
        when no matching block exists. Lookup failures leave hits unchanged.

        ``FusedBlockSearch.run`` always passes ``promote_rows=False``:
        every kind on that path (``paper``, ``cfp``, ``datasheet`` —
        all :class:`PaperHandler` subclasses) renders a ranked
        chunk/paper table where a promoted record row would consume a
        page slot and drop the ref's other hits. Only the callout
        changes: ranked chunk and paper pages retain all their slots,
        body preference and diversity caps (gr681157).
        ``PaperHandler.search_hits`` uses the ``promote_rows=True``
        default for cross-kind search: a representative card or first
        body chunk is prepended per match, deduplicating by
        ref_id. See :func:`_representative_block_for_ref`.

        ``include_ref_ids`` bounds title matches to the dispatch-resolved
        ``serves=``/``cited=``/``hubbed=`` inclusion set. ``exclude_ref_ids``
        removes ``exclude=``/``uncited=`` matches at the trigram query too;
        neither callouts nor promoted rows may escape the search scope.

        Returns ``(hits, callout_lines, promoted_ref_ids)``. With promotion
        disabled, hits are unchanged and promoted_ref_ids is empty. With it
        enabled, this method stamps promoted triples with ``float("inf")``:
        the renderer’s record-row sentinel (``pa`` handle and citation).
        ``PaperHandler.search_hits`` converts that sentinel to a finite
        score and pins promoted refs ahead of the cross-kind RRF order.
        """
        import logging

        log = logging.getLogger("precis.handlers.paper")

        try:
            matches = self.store.find_refs_by_title_similarity(
                kind=kind, q=q, limit=3, exclude_ref_ids=exclude_ref_ids
            )
            if not matches:
                return hits, [], set()
            match_ids = [rid for rid, _sim in matches]
            if include_ref_ids is not None:
                allowed = set(include_ref_ids)
                match_ids = [rid for rid in match_ids if rid in allowed]
                if not match_ids:
                    return hits, [], set()
            existing = {h[1].id: h for h in hits}
            refs_map = self.store.fetch_refs_by_ids(match_ids)
            front: list[Any] = []
            callouts: list[tuple[str, str]] = []
            for rid in match_ids:
                ref = refs_map.get(rid)
                if ref is not None:
                    callouts.append(_title_match_line(ref))
                if not promote_rows:
                    continue
                if rid in existing:
                    front.append(existing[rid])  # reorder, don't refetch
                    continue
                if ref is None:
                    continue
                block = _representative_block_for_ref(self.store, rid)
                if block is None:
                    continue
                front.append((block, ref, float("inf")))
            if not front:
                # Nothing promotable (no readable block on any match),
                # but the record match itself is still the answer — keep
                # the callout so the caller learns the paper is held.
                return hits, callouts, set()
            front_ids = {h[1].id for h in front}
            rest = [h for h in hits if h[1].id not in front_ids]
            return (front + rest)[:page_size], callouts, front_ids
        except Exception:  # pragma: no cover — relevance aid, never fatal
            log.warning(
                "paper search: title introducer failed for %r", q, exc_info=True
            )
            return hits, [], set()

    def run(
        self,
        *,
        q: str,
        scope: str | None,
        tags: list[str] | None,
        page_size: int,
        page: int,
        exclude: list[str] | None,
        mode: str | None,
        after: int | str | None,
        before: int | str | None,
        queries: list[str] | None,
        answers: list[str] | None,
        per_paper: int | None,
        unique_per: str = "chunk",
        extra_exclude_ref_ids: list[int] | None = None,
        extra_include_ref_ids: list[int] | None = None,
        has_body: bool | None = None,
        chunk_kinds: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        # Retrieve up to 1000 matched chunks without a per-paper cap or
        # title/DOI shortcuts.
        keyword_pool: bool = False,
        # The spellable cohort echo ``PaperHandler.search`` collects for
        # the trailer hints (gr653528 review) — passed straight through
        # to the result untouched; the renderer re-issues them in
        # follow-up ``search(...)`` calls so a continuation can't
        # silently widen past the caller's read-state/id/cohort bounds.
        cohort_args: dict[str, Any] | None = None,
        cohort_kwargs: dict[str, Any] | None = None,
        cohort_note: str | None = None,
    ) -> BlockSearchResult:
        # Local import — paper.py imports this module lazily, so by the
        # time ``run`` executes paper.py is fully loaded; see this
        # module's docstring for why the import is deferred rather than
        # top-level. ``_DOI_RE`` is the one canonical pattern in
        # ``_identifiers_ops`` (gr516333).
        from precis.handlers.paper import (
            _maybe_resolve_doi,
            _suggest_paper_slugs,
        )
        from precis.store._identifiers_ops import _DOI_RE

        kind = self.kind

        # ``unique_per='paper'`` renders one row per ref — the store's
        # ``per_paper=1`` + ``prefer_body`` collapse (R14) on the fused
        # candidate list, so the mode always takes the multi-leg path even
        # on a plain ``q``. ``PaperHandler.search`` resolves the default
        # (chunk under ``scope=``/``mode='verbatim'``) and rejects an
        # explicit ``unique_per='paper'`` + verbatim pair; the clamp here
        # is belt-and-braces for direct (agentic-tier) callers of run().
        paper_rows = (
            unique_per == "paper" and (mode or "hybrid").strip().lower() != "verbatim"
        )

        # Bare-DOI short-circuit (gr244678): ``q=`` shaped exactly like a
        # DOI (``_DOI_RE`` is anchored ``^...$``, so a DOI embedded in a
        # longer free-text query never matches here — that case falls
        # through to the ordinary lexical/semantic path below, on
        # purpose: extracting a DOI substring out of free text is a much
        # less certain feature than an exact-DOI query) for an
        # already-ingested paper used to run the ordinary block search
        # anyway. A raw DOI string essentially never appears verbatim in
        # tokenized chunk text, so that search came back empty and the
        # renderer's empty-hits branch — which pattern-matches the same
        # DOI shape — asserted "not in the local corpus" for a paper
        # that WAS fully ingested (e.g. ``10.1093/hmg/ddu099`` / pa244039).
        #
        # Resolve the DOI first — the same ``find_paper_slug_by_doi``
        # lookup ``scope=``'s DOI resolution already uses via
        # ``_maybe_resolve_doi`` below — and when it hits, short-circuit
        # straight to that paper as the sole result via the exact same
        # "record callout + promoted representative block" mechanism the
        # title-similarity introducer uses (see
        # ``_inject_title_matches`` / ``_representative_block_for_ref``)
        # rather than inventing a new rendering shape.
        #
        # Only takes the fast path on an otherwise-plain call (no
        # scope=/tags=/after=/before=/exclude=/broad-retrieval knobs, no
        # chunk-kind restriction, and page=1) — any of those means the
        # caller is intentionally filtering/paginating, so fall through
        # to the real search instead of second-guessing it.
        # ``doi_resolved_id`` is still computed either way and threaded
        # onto the returned ``BlockSearchResult`` so the renderer's
        # empty-hits branch can give correct guidance even when the
        # fast path was skipped (fix 2 — belt-and-braces).
        doi_query_match = _DOI_RE.match(q.strip())
        doi_query = doi_query_match.group(1) if doi_query_match is not None else None
        doi_resolved_slug = (
            self.store.find_paper_slug_by_doi(doi_query)
            if doi_query is not None
            else None
        )
        doi_resolved_id: str | None = None
        doi_resolved_ref: Any | None = None
        if doi_resolved_slug is not None:
            doi_resolved_ref = resolve_live_slug_ref(
                self.store, kind=kind, id=doi_resolved_slug
            )
            doi_resolved_id = (
                handle_registry.try_format(doi_resolved_ref.kind, doi_resolved_ref.id)
                or doi_resolved_ref.slug
                or f"{kind}:{doi_resolved_ref.id}"
            )
            if (
                not keyword_pool
                and page == 1
                and scope is None
                and after is None
                and before is None
                and not tags
                and not exclude
                and not queries
                and not answers
                and per_paper is None
                and not chunk_kinds
            ):
                # The ref-level filters arriving on the id channels —
                # the dispatch-resolved ``cited=``/``uncited=``/
                # ``hubbed=`` cohort plus whatever ``PaperHandler``
                # folded onto it (``unread``/``ingested_*``/``id_min``/
                # ``id_max``/``min_quartile``/``serves=``/…), the
                # ``has_body`` flag and the ``exclude_tags`` drop-list —
                # must hold on the resolved ref too (gr653528 review:
                # the fast path used to promote the paper even when the
                # caller's cohort excluded it — a read paper on an
                # ``unread`` sweep, an out-of-range id, an out-of-scope
                # ``cited=`` hit). A bare-DOI ``q`` is an identifier
                # lookup, so membership is decidable in one
                # ``filtered_ref_clauses`` probe — the same WHERE the
                # listings and count view share — without running the
                # text legs a DOI can never match anyway.
                from precis.store._refs_ops import filtered_ref_clauses

                clauses, params = filtered_ref_clauses(
                    kind=kind,
                    include_ref_ids=(
                        [doi_resolved_ref.id]
                        if extra_include_ref_ids is None
                        or doi_resolved_ref.id in extra_include_ref_ids
                        else []
                    ),
                    exclude_ref_ids=list(extra_exclude_ref_ids or ()),
                    has_body=has_body,
                    exclude_tags=exclude_tags,
                )
                with self.store.pool.connection() as conn:
                    in_scope = (
                        conn.execute(
                            "SELECT 1 FROM refs r WHERE " + " AND ".join(clauses),
                            params,
                        ).fetchone()
                        is not None
                    )
                if not in_scope:
                    return BlockSearchResult(
                        kind=kind,
                        q=q,
                        mode=mode,
                        page=page,
                        page_size=page_size,
                        scope=scope,
                        hits=[],
                        year_notice="",
                        broad=False,
                        broad_has_more=False,
                        unique_per="paper" if paper_rows else "chunk",
                        single_page_has_more=False,
                        doi_scope_filtered=True,
                        doi_resolved_id=doi_resolved_id,
                        cohort_args=cohort_args or {},
                        cohort_kwargs=cohort_kwargs or {},
                        cohort_note=cohort_note,
                    )
                block = _representative_block_for_ref(self.store, doi_resolved_ref.id)
                hits = (
                    [(block, doi_resolved_ref, float("inf"))]
                    if block is not None
                    else []
                )
                return BlockSearchResult(
                    kind=kind,
                    q=q,
                    mode=mode,
                    page=page,
                    page_size=page_size,
                    scope=scope,
                    hits=hits,
                    year_notice="",
                    broad=False,
                    broad_has_more=False,
                    unique_per="paper" if paper_rows else "chunk",
                    single_page_has_more=False,
                    total=(1 if hits else None),
                    title_matches=(
                        [_title_match_line(doi_resolved_ref)] if hits else []
                    ),
                    doi_match=True,
                    doi_resolved_id=doi_resolved_id,
                    cohort_args=cohort_args or {},
                    cohort_kwargs=cohort_kwargs or {},
                    cohort_note=cohort_note,
                )

        # Publish-date filter: ``after`` / ``before`` are inclusive
        # publication-year bounds (the corpus stores year, not full
        # dates). Validate at the agent boundary so a bad bound is a
        # clean error rather than zero silent hits.
        year_from = _coerce_search_year(after, "after")
        year_to = _coerce_search_year(before, "before")
        if year_from is not None and year_to is not None and year_from > year_to:
            raise BadInput(
                f"after={year_from} is later than before={year_to}",
                next=f"{render_verb('search', kind, q='…', after=2019, before=2023)}",
            )

        # Validate the filter at the agent boundary. Same canonical-form
        # rejection as ``put(tags=...)`` so an agent that wrote
        # ``tags=['urgent']`` gets the same error shape it'd get on
        # write — not silently zero hits.
        # Per-kind axis enforcement: passing kind='paper' here means a
        # filter like ``tags=['STATUS:open']`` raises BadInput at the
        # boundary instead of silently returning zero hits — papers
        # have no STATUS axis. (Critic per-kind-axis follow-up.)
        normalized_tags = Tag.normalize_filter(tags, kind=kind)

        scope_ref_id: int | None = None
        if scope is not None:
            # ``scope=`` accepts a universal handle (``pa<id>`` /
            # ``pc<id>``) — the form output now emits — resolving it to the
            # paper's ref_id; else the legacy slug / DOI path.
            scope_is_handle = handle_registry.parse(str(scope)) is not None
            scope_resolved = (
                self.store.resolve_handle(str(scope)) if scope_is_handle else None
            )
            if scope_resolved is not None:
                scope_ref_id = scope_resolved.ref_id
            elif scope_is_handle:
                # gr340059: ``scope=`` is well-formed handle *syntax*
                # (``pa<id>``, ``pc<id>``, …) that ``resolve_handle``
                # couldn't find a live row for (never existed, or
                # soft-deleted with no supersede survivor). Raise here
                # instead of falling into the slug path below — that
                # path's ``resolve_live_slug_ref`` calls anything
                # unresolved a "slug", which is wrong (and confusing) for
                # an input that was never a slug to begin with; it also
                # misdirects toward `_suggest_paper_slugs` fuzzy-slug
                # suggestions, which don't apply to a dead numeric handle.
                raise NotFound(
                    f"{kind} handle {str(scope)!r} not found",
                    next=f"{render_verb('search', kind, q='...')} to find one",
                )
            else:
                scope_slug = _maybe_resolve_doi(self.store, str(scope), kind=kind)
                scope_ref = resolve_live_slug_ref(
                    self.store,
                    kind=kind,
                    id=scope_slug,
                    next_hint=f"{render_verb('search', kind, q='...')} to find one",
                    options=lambda: _suggest_paper_slugs(
                        scope, store=self.store, kind=kind
                    ),
                )
                scope_ref_id = scope_ref.id

        # ``exclude=['slug1', 'dr…', 'dc…']`` drops every block of the
        # listed/resolved papers from the result set. Coarse / ref-level: a
        # ``slug~38`` entry is treated as ``slug``. Bare paper slugs/DOIs
        # that don't resolve are silently dropped — the agent's exclude
        # list may carry ids that no longer resolve, and we'd rather
        # quietly skip than fail the whole search. A ``dr…`` (whole
        # draft) / ``dc…`` (draft-chunk subtree) container entry instead
        # resolves to every paper cited (pa/pc/fi-closure) anywhere
        # within — see ``_exclude_closure`` — and raises BadInput naming
        # the entry when the container itself doesn't resolve (Reto
        # named a specific container; silently ignoring it would be a
        # surprise, unlike a stale bare slug).
        # ``extra_exclude_ref_ids`` is the dispatch-resolved ``uncited=``
        # closure (already-cited-source ref_ids, pre-resolved — see
        # ``runtime.dispatch._resolve_uncited_exclude`` /
        # ``precis.backfill.candidates.draft_cited_ref_ids``). It merges
        # into the same ``exclude_ref_ids`` the ``exclude=`` slug/container
        # list resolves to, so both filters run in the ONE SQL query below
        # rather than a post-hoc cull after ranking.
        # gr311339 hardening: timing breadcrumb around exclude resolution
        # — batched (see ``_exclude_closure``'s module docstring) but
        # still a store round trip per *container*/DOI entry, so a large
        # or pathological exclude= list is a plausible hang suspect.
        # DEBUG-only; never fatal, never changes behavior.
        _stage_t0 = time.monotonic()
        exclude_resolved = resolve_exclude_paper_ids(
            exclude, store=self.store, kind=kind
        )
        exclude_ref_ids: list[int] = sorted(
            exclude_resolved | set(extra_exclude_ref_ids or ())
        )
        # ``extra_include_ref_ids`` is the dispatch-resolved ``cited=``/
        # ``hubbed=True`` closure — the inclusion mirror of
        # ``extra_exclude_ref_ids`` (``runtime.dispatch._resolve_cited_include``
        # / ``._resolve_hubbed_facet``). No ``include=`` slug counterpart
        # exists to merge with, so this threads straight through.
        # ``is not None`` (not truthy): an empty list means "restricted to
        # zero sources" and must return zero hits, never fall through
        # unfiltered like an empty ``exclude_ref_ids`` correctly does.
        include_ref_ids: list[int] | None = (
            list(extra_include_ref_ids) if extra_include_ref_ids is not None else None
        )
        # gr340059: a handle-shaped exclude= entry (``pa<id>`` etc.) that
        # doesn't resolve to a live ref is a caller-visible skip-list
        # mistake, not a stale-slug shrug — say so instead of quietly
        # searching as if it were never named. Matches the ``year_notice``
        # wiring just below: a ``\n\n⚠ …`` string threaded onto
        # ``BlockSearchResult`` and appended at every render branch.
        exclude_notice = ""
        if exclude_resolved.dead_handles:
            n_dead = len(exclude_resolved.dead_handles)
            listed = ", ".join(repr(h) for h in exclude_resolved.dead_handles)
            exclude_notice = (
                f"\n\n⚠ exclude=: {n_dead} handle{'s' if n_dead != 1 else ''} "
                f"not found, so not excluded: {listed}"
            )
        _log.debug(
            "paper search: exclude-resolution stage took %.3fs (%d entries -> %d ids)",
            time.monotonic() - _stage_t0,
            len(exclude or []),
            len(exclude_ref_ids),
        )

        # ``max_distance`` enforces a semantic relevance floor so a
        # nonsense query (``'xyzzy frobnicate quux'``) returns an
        # empty response instead of the top-K closest random blocks.
        # The lexical leg already has a natural zero (the tsquery
        # either matches or it doesn't); the floor is sem-only.
        # (Critic MAJOR #3.)
        # The floor is a *corpus-wide* guard: under ``scope=`` the
        # candidate set is a single paper, where "the closest blocks
        # this paper has" IS an honest answer — a long natural-language
        # query whose distances all sit above the floor must not come
        # back empty while single keywords hit (gr510534). So the floor
        # lifts when scope names one ref, paired with the store legs'
        # OR-ed lexical retry under the same scope — except for a
        # DOI-shaped ``q``: that is an identifier, not a natural-language
        # ask, and an empty scoped result is what lets the renderer's
        # DOI branch say "this DOI is already in the local corpus"
        # instead of masking it behind closest-chunk noise.
        sem_floor = (
            None
            if scope_ref_id is not None and doi_query is None
            else SEMANTIC_DISTANCE_FLOOR
        )
        # page=N → offset = (page-1) * page_size. Clamped to >= 0 so a 7B
        # caller passing ``page=0`` doesn't blow the query up.
        search_offset = max(0, (int(page) - 1) * int(page_size))

        # ``card_combined`` (the embedded title+authors+abstract+keywords
        # card, ``ord=-1``) is opted into the search so a *title* / meta
        # query surfaces the paper even when no body block matches — the
        # card is reachable in both the lexical and semantic legs. Body
        # chunks still win per paper (see the dedup below); the card is
        # only a fallback introducer, not a quotable hit.
        # Broad / high-recall retrieval (Tier-1 fusion): when the caller
        # supplies extra query reformulations (``queries=``) and/or
        # hypothetical-answer passages (``answers=``, HyDE), or asks for a
        # per-paper diversity cap, fuse every leg via reciprocal-rank
        # fusion instead of the single lex+sem pass — a chunk that
        # surfaces across phrasings wins, killing the single-query
        # formulation sensitivity. Plain calls (no extras, no cap) take
        # the unchanged single path. (precis-search-help → "Broad
        # retrieval".)
        extra_queries = [s for s in (queries or []) if s and s.strip()]
        hyde_answers = [s for s in (answers or []) if s and s.strip()]
        # The per-ref cap the store applies. Paper rows are the cap-1 case;
        # a caller-passed ``per_paper`` keeps its meaning only in chunk
        # mode (``PaperHandler.search`` rejects per_paper>=2 alongside
        # paper rows, and ``per_paper=1`` is the cap the mode already
        # applies — it does not make the call "broad").
        per_paper_cap = 1 if paper_rows else per_paper
        # ``paper_rows`` already excludes verbatim — the verbatim early
        # return in ``search_chunks_multi`` applies no cap at all, so it
        # must not opt into body preference.
        capped_body_search = (
            kind == "paper"
            and per_paper_cap is not None
            and (mode or "hybrid").strip().lower() != "verbatim"
        )
        broad = bool(extra_queries or hyde_answers) or (
            per_paper is not None and not paper_rows
        )
        # ``broad_has_more``: the fused candidate list extended past this
        # page's slice (probed via limit+1 below). Broad mode's more-hint
        # signal — the lexical count of the primary q is the wrong
        # universe for fused results (it can be < len(hits), or 0 when
        # only a rephrasing/HyDE leg matched).
        broad_has_more = False
        # Single-leg fallback more-hint signal (gr311338): a probe-based
        # "more beyond this page" flag, populated below for the non-broad
        # path. Exists because ``mode='semantic'`` has no honest lexical
        # "of K" total to gate on (see the ``total`` computation further
        # down) — ``search_chunks`` over-fetches one extra row so the
        # renderer can offer/withhold its steering rows without claiming
        # a count it never searched for.
        single_page_has_more = False
        # Paper rows ride the same fused path as broad retrieval: the
        # per_paper=1 collapse needs the whole candidate pool, not the
        # top slice the single-leg path returns. ``ref_counts`` feeds the
        # per-row ``more`` counter (pre-cap pool hits per ref).
        ref_counts: dict[int, int] = {}
        score_is_distance = False
        if broad or paper_rows or keyword_pool:
            # Semantic legs embed q + each reformulation + each HyDE
            # answer — in ONE batch call (q is NOT embedded separately;
            # up to 17 serial embed_one round trips collapsed). A missing
            # embedder, or a failing one under hybrid/default, degrades
            # the broad search to its lexical legs (empty vecs); an
            # explicit mode='semantic' with a failing embedder raises
            # (see :func:`_embed_query_batch`), and ``mode='lexical'``
            # skips embedding entirely.
            q_texts = [q, *extra_queries]
            query_vecs: list[list[float]] = []
            if (mode or "hybrid").strip().lower() not in ("lexical", "verbatim"):
                _stage_t0 = time.monotonic()
                query_vecs = _embed_query_batch(
                    self.embedder, [q, *extra_queries, *hyde_answers], mode
                )
                _log.debug(
                    "paper search: embed stage (broad, %d texts) took %.3fs",
                    1 + len(extra_queries) + len(hyde_answers),
                    time.monotonic() - _stage_t0,
                )
            # Probe one row past the page so ``broad_has_more`` is exact
            # for the has-more gate, then slice back to page_size.
            _stage_t0 = time.monotonic()
            probe = self.store.chunks.search_chunks_multi(
                q_texts=q_texts,
                query_vecs=query_vecs,
                mode=mode,
                kind=kind,
                scope_ref_id=scope_ref_id,
                tags=normalized_tags,
                limit=1000 if keyword_pool else page_size + 1,
                offset=search_offset,
                max_distance=sem_floor,
                exclude_ref_ids=exclude_ref_ids or None,
                include_ref_ids=include_ref_ids,
                year_from=year_from,
                year_to=year_to,
                card_kinds=("card_combined",),
                has_body=has_body,
                per_paper=None if keyword_pool else per_paper_cap,
                prefer_body=capped_body_search,
                pool_per_leg=1000 if keyword_pool else 80,
                chunk_kinds=chunk_kinds,
                ref_counts_out=ref_counts if paper_rows else None,
                exclude_tags=exclude_tags,
            )
            _log.debug(
                "paper search: SQL legs stage (broad, mode=%s, %d legs) took %.3fs",
                mode,
                len(q_texts) + len(query_vecs),
                time.monotonic() - _stage_t0,
            )
            broad_has_more = len(probe) > page_size
            hits = probe if keyword_pool else probe[:page_size]
        else:
            # Compute the query embedding for the semantic leg. A missing
            # embedder, or a failing one under hybrid/default, degrades to
            # lexical-only (query_vec=None) rather than 500 the whole
            # search — the lexical leg still answers (gripe #38684). An
            # explicit mode='semantic' with a failing embedder raises
            # instead (gripe #254606). See :func:`query_vec_for`.
            _stage_t0 = time.monotonic()
            query_vec = query_vec_for(self.embedder, q, mode)
            # A single-leg ``mode='semantic'`` search that actually ran
            # the vector leg (the store dispatcher falls to lexical when
            # ``query_vec`` is None) scores in cosine DISTANCE, smaller =
            # better; every other path (multi-leg RRF, fused, lexical)
            # is bigger-better — normalised to similarity just below
            # (gr614312).
            score_is_distance = scores_are_distances(mode, query_vec)
            _log.debug(
                "paper search: embed stage (single-leg, mode=%s) took %.3fs",
                mode,
                time.monotonic() - _stage_t0,
            )
            # Probe one row past the page — same trick as the broad leg
            # above — so ``single_page_has_more`` is exact for the
            # renderer's continuation hint even when ``mode='semantic'``
            # leaves no honest ``total`` to compare against.
            _stage_t0 = time.monotonic()
            probe = self.store.chunks.search_chunks(
                q=q,
                query_vec=query_vec,
                mode=mode,
                kind=kind,
                scope_ref_id=scope_ref_id,
                tags=normalized_tags,
                limit=page_size + 1,
                offset=search_offset,
                max_distance=sem_floor,
                exclude_ref_ids=exclude_ref_ids or None,
                include_ref_ids=include_ref_ids,
                year_from=year_from,
                year_to=year_to,
                card_kinds=("card_combined",),
                has_body=has_body,
                chunk_kinds=chunk_kinds,
                exclude_tags=exclude_tags,
            )
            _log.debug(
                "paper search: SQL legs stage (single-leg, mode=%s) took %.3fs",
                mode,
                time.monotonic() - _stage_t0,
            )
            single_page_has_more = len(probe) > page_size
            hits = probe[:page_size]
        # gr614312: convert a distance page to similarity at the
        # boundary so every downstream consumer — the downrank below,
        # the ``float('inf')`` sentinel arithmetic, any reader of the
        # triple's third element — sees the same bigger-is-better score
        # convention ``search_merge`` documents (the conversion is
        # order-preserving: ``1 - d`` is monotonically decreasing).
        if score_is_distance:
            hits = [
                (block, ref, distance_as_similarity(score))
                for block, ref, score in hits
            ]
        _pre_dedup_n = len(hits)
        hits = _dedup_card_hits(hits)
        # gr460340: ``total`` counts raw chunk rows (card + body), so every
        # card the dedup just dropped inflates it by one relative to the
        # distinct rows the page can show.
        card_dedup_dropped = _pre_dedup_n - len(hits)
        # Retraction downrank — must run before title injection below,
        # which stamps a float('inf') sentinel score that a
        # multiplicative penalty can't touch (see
        # ``_apply_retraction_downrank``'s docstring).
        hits = _apply_retraction_downrank(hits)

        # Title introducer: a query that *is* a paper's title
        # ("attention is all you need") gets stripped by FTS to its
        # content words ('attent' & 'need'), so the exact paper's short
        # card loses on ts_rank and never reaches the first page. On an
        # unfiltered first-page search, surface near-exact title matches
        # at the top. Gated tightly (plain query only, high similarity
        # bar) so an ordinary keyword search is untouched.
        title_matches: list[tuple[str, str]] = []
        if (
            not keyword_pool
            and page == 1
            and scope_ref_id is None
            and year_from is None
            and year_to is None
            and not normalized_tags
            # A ``chunk_kind`` filter must hold on every row — an
            # injected card/body block would violate it.
            and not chunk_kinds
        ):
            hits, title_matches, _promoted = self._inject_title_matches(
                hits,
                q=q,
                kind=kind,
                page_size=page_size,
                # Record rows belong in the callout, not in chunk
                # slots: promotion also drops other hits of that ref.
                # Every kind on this path (paper, cfp, datasheet —
                # PaperHandler subclasses) renders the same ranked
                # chunk/paper table, so none promotes (gr681157).
                promote_rows=False,
                include_ref_ids=include_ref_ids,
                exclude_ref_ids=exclude_ref_ids,
            )

        # When a publish-date filter is active, count papers that match
        # the query but have NO year — they're silently dropped by the
        # range predicate. Surfacing the count keeps an empty/short
        # year-range result from reading as "nothing exists" when the
        # real cause is missing metadata (the corpus has many such rows).
        year_notice = ""
        if year_from is not None or year_to is not None:
            omitted = self.store.chunks.count_paper_yearless_matches(
                q=q,
                scope_ref_id=scope_ref_id,
                tags=normalized_tags,
                exclude_ref_ids=exclude_ref_ids or None,
                include_ref_ids=include_ref_ids,
            )
            if omitted:
                lo = str(year_from) if year_from is not None else "…"
                hi = str(year_to) if year_to is not None else "…"
                year_notice = (
                    f"\n\n⚠ {omitted} matching paper(s) omitted — no publication "
                    f"year on record, so the {lo}..{hi} filter can't place them. "
                    "Fix metadata via /papers/triage, or drop after=/before= to "
                    "include them."
                )

        total: int | None = None
        paper_total: int | None = None
        if hits:
            # Salience: heat the chunks this page surfaced (block-level).
            # One set-based bump; no-op for dream-actor reads.
            self.store.chunks.bump_salience([block.id for block, _ref, _score in hits])

            # Total-hits header: count the universe the *executed mode*
            # actually searched, so the agent sees an honest "10 of K"
            # (gr311338 — this used to be ``count_chunks_lexical`` for
            # EVERY mode, so a ``mode='verbatim'`` search with e.g. zero
            # keyword-containment hits could still report "10 of 386"
            # from the unrelated FTS universe; the "N of K" more-hint
            # gate below then invited steering rows that mode could
            # never back with an honest count).
            #
            # ``exclude_ref_ids`` is forwarded so the K reported in the
            # header is the *remaining* universe — i.e. when the caller
            # already excluded 5 papers, "10 of 42" tells them how many
            # hits are still left after their skip-list. Without this,
            # the header would lie ("10 of 47") and a 7B model would
            # think they had more results ahead than actually
            # exist.
            #
            # Broad mode has no honest K: the lexical count of the primary
            # ``q`` is the wrong universe for a *fused* result set — the
            # rephrasing / HyDE legs surface rows q's tsquery never matches,
            # so K can be < len(hits) or 0 (which used to silently drop the
            # "of K" headline AND mis-gate the more-hint trailer). Pass
            # total=None (headline renders the plain count, no "of K") and
            # gate the nav on ``broad_has_more`` instead.
            #
            # Mode-aware total (gr311338): each ``mode=`` runs a genuinely
            # different retrieval query against a different candidate pool
            # (search_chunks_lexical / _semantic / _keywords are three
            # different WHERE clauses) — the header must count THAT
            # mode's universe, not always the plain-lexical one, or it
            # reports a K the caller never actually searched (verbatim's
            # keyword-containment pool is routinely orders of magnitude
            # smaller than the lexical FTS pool for the same query).
            # ``mode='verbatim'`` gets its own honest count
            # (count_chunks_keywords mirrors search_chunks_keywords's
            # ``_verbatim_pred`` clause); ``mode='semantic'`` has no
            # honest count available (cosine hits aren't gated by the
            # lexical tsquery at all) so it gets ``total=None`` — same
            # "no of-K header, gate nav on presence" treatment broad mode
            # already uses, for the same reason.
            if not broad:
                _stage_t0 = time.monotonic()
                m = (mode or "hybrid").strip().lower()
                if m == "verbatim":
                    # search_chunks(mode='verbatim') ran
                    # search_chunks_keywords(terms=q.split()) — mirror the
                    # terms to count the same keyword and phrase pool,
                    # including the TSV candidate cap outside direct-scan scopes.
                    total = self.store.chunks.count_chunks_keywords(
                        terms=q.split(),
                        kind=self.kind,
                        scope_ref_id=scope_ref_id,
                        tags=normalized_tags,
                        exclude_ref_ids=exclude_ref_ids or None,
                        include_ref_ids=include_ref_ids,
                        card_kinds=("card_combined",),
                        year_from=year_from,
                        year_to=year_to,
                        chunk_kinds=chunk_kinds,
                    )
                elif m == "semantic":
                    # ANN top-k has no honest denominator to report — an
                    # explicit mode='semantic' either raises (embedder
                    # down) or returns a real vector (query_vec_for), so
                    # this branch always means the search genuinely ran
                    # semantic-only; omit "of K" rather than fabricate
                    # one. ``single_page_has_more`` (the +1 probe above)
                    # drives pagination instead — see the renderer.
                    total = None
                else:
                    # lexical, or hybrid/fused (default): the same
                    # ``websearch_to_tsquery`` predicate this counts is
                    # also ``search_chunks_fused``'s ``lex`` CTE verbatim
                    # (identical WHERE clauses) — RRF fuses it via UNION
                    # with a ``sem`` CTE, so the true fused-reachable set
                    # can be a *superset* (a chunk that only matches
                    # semantically still surfaces). This count is
                    # therefore a safe lower bound on fused's universe —
                    # never a fabricated one, occasionally conservative —
                    # which keeps the "never claim a universe the mode
                    # didn't search" invariant even though it isn't an
                    # exact fused total. mode='lexical' has no such caveat
                    # (this *is* its exact universe).
                    lexical_totals: dict[str, int] = {}
                    total = self.store.chunks.count_chunks_lexical(
                        q=q,
                        kind=self.kind,
                        scope_ref_id=scope_ref_id,
                        tags=normalized_tags,
                        exclude_ref_ids=exclude_ref_ids or None,
                        include_ref_ids=include_ref_ids,
                        card_kinds=("card_combined",),
                        chunk_kinds=chunk_kinds,
                        totals_out=lexical_totals if paper_rows else None,
                        cap=_COUNT_CAP if paper_rows else None,
                    )
                    if lexical_totals.get("capped"):
                        # Broad match set: the exact K is a full scan
                        # (gr796551). Drop the denominator; the +1 probe
                        # drives paging.
                        total = None
                    elif paper_rows:
                        # Get both headline denominators without scanning
                        # the broad OR match set twice.
                        paper_total = max(len(hits), lexical_totals["refs"])
                _log.debug(
                    "paper search: SQL legs stage (total count, mode=%s) took %.3fs",
                    m,
                    time.monotonic() - _stage_t0,
                )

        return BlockSearchResult(
            kind=kind,
            q=q,
            mode=mode,
            page=page,
            page_size=page_size,
            scope=scope,
            hits=hits,
            year_notice=year_notice,
            broad=broad,
            broad_has_more=broad_has_more,
            single_page_has_more=single_page_has_more,
            exclude_notice=exclude_notice,
            extra_queries=extra_queries,
            hyde_answers=hyde_answers,
            # The caller-supplied cap (echoed into broad continuations) —
            # not ``per_paper_cap``, which carries paper mode's internal 1.
            per_paper_cap=per_paper,
            unique_per="paper" if paper_rows else "chunk",
            paper_ref_counts=ref_counts if paper_rows else {},
            paper_total=paper_total,
            total=(
                None if total is None else max(len(hits), total - card_dedup_dropped)
            ),
            title_matches=title_matches,
            # ``doi_resolved_id`` survives even when the fast-path guard
            # above declined to short-circuit (e.g. an explicit
            # ``scope=``/``exclude=`` alongside a bare-DOI ``q=``) — the
            # renderer's empty-hits branch still needs it so a DOI that
            # DOES resolve, but whose filtered/real search still came
            # back empty, never says "not in the local corpus" (fix 2).
            doi_resolved_id=doi_resolved_id,
            ref_sizes=self.store.chunks.body_byte_counts(
                {ref.id for _b, ref, s in hits if s == float("inf")}
            ),
            cohort_args=cohort_args or {},
            cohort_kwargs=cohort_kwargs or {},
            cohort_note=cohort_note,
        )


@dataclass
class PaperSearchResultRenderer:
    """Renders a :class:`BlockSearchResult` into the agent-facing ``Response``.

    Pure formatting — no store calls. The empty-hits branch (DOI-shaped
    query detection + fetch-pipeline guidance) and the non-empty branch
    (headline + TOON table + steering trailer) mirror the former
    ``PaperHandler.search()`` tail exactly.
    """

    kind: str

    def render(self, result: BlockSearchResult) -> Response:
        # Local import — see this module's docstring: paper.py is fully
        # loaded by the time a search actually runs (this module is only
        # imported lazily from inside ``PaperHandler.search()``).
        from precis.store._identifiers_ops import _DOI_RE

        kind = self.kind
        q = result.q
        hits = result.hits
        year_notice = result.year_notice
        exclude_notice = result.exclude_notice

        # Same-search continuations re-issue the caller's cohort
        # verbatim (gr653528 review): the spellable ref-level filters
        # the handler collected on the result — ``unread``/ingest
        # bounds/id bounds, ``min_quartile``, the serves/stamp/link
        # cohorts, ``has_fulltext``, ``record_type``, ``chunk_kind``,
        # plus ``tags``/``exclude``/``after``/``before``. A hint that
        # dropped them silently widens to papers the call never asked
        # for — a read paper on an ``unread`` retro sweep, an
        # out-of-window landing on a daily one. Dispatch-injected
        # cohorts (``cited=``/``uncited=``/``hubbed=``) resolve to id
        # lists before the handler sees them — nothing to respell —
        # so ``cohort_note`` names them on the hint's description for
        # the caller to re-add by hand.
        cohort_note = f" — {result.cohort_note}" if result.cohort_note else ""

        if not hits:
            # Use the canonical Next: block shape rather than an
            # inline ``next: ...`` prose line. The critic rules
            # (C17 / D12) say trailers share one delimiter style
            # across kinds, and the empty-search branch was the
            # last holdout of the lowercase-prose shape. (c5
            # unified-trailer patch.)
            #
            # DOI-shaped queries that miss are the dominant friction
            # case: agents fire 3-5 keyword variants trying to find a
            # paper that isn't in the corpus. Detect the DOI shape and
            # route to the structured stub-fetch pathway (finding +
            # ``precis worker --only fetch``) instead of suggesting a
            # wider search that will also miss.
            # Noun is the actual kind, not a hardcoded "paper": cfp and
            # datasheet subclass PaperHandler and reuse this search path,
            # so a literal "paper" leaked the wrong kind
            # (`no paper blocks match` on a cfp/datasheet search).
            body = f"no {kind} blocks match {q!r}"
            # A title/DOI match with no promotable block still answers the
            # question the caller actually asked ("is this paper here?").
            callout_label = "DOI match" if result.doi_match else "Title match"
            body += _render_title_callout(result.title_matches, label=callout_label)
            if result.title_matches:
                open_desc = (
                    "open the matched paper — TOC reading entry point"
                    if result.doi_match
                    else "open the title-matched paper — TOC reading entry point"
                )
                # The byline hint keeps the cohort too — minus
                # ``chunk_kind``, the one hit-shape key the record
                # lookup refuses.
                bl_args = {
                    "title": q,
                    **{
                        k: v for k, v in result.cohort_args.items() if k != "chunk_kind"
                    },
                }
                bl_call = f"{
                    render_verb(
                        'search',
                        kind,
                        args=bl_args,
                        **result.cohort_kwargs,
                    )
                }"
                return Response(
                    body=body
                    + render_next_section(
                        [
                            (
                                f"{render_verb('get', kind, id=str(result.title_matches[0][0]), view='toc')}",
                                open_desc,
                            ),
                            (
                                bl_call,
                                "list every paper whose title matches" + cohort_note,
                            ),
                        ]
                    )
                    + year_notice
                    + exclude_notice
                )
            doi_re_match = _DOI_RE.match(q.strip())
            if doi_re_match is not None and result.doi_resolved_id is not None:
                # Belt-and-braces (fix 2): FusedBlockSearch already
                # confirmed via ``find_paper_slug_by_doi`` that this DOI
                # resolves to an ingested paper — via the short-circuit
                # above (skipped here only when the block lookup itself
                # came up empty, e.g. a bare stub with no chunks) or
                # because an extra knob (``scope=``/``exclude=``/etc.)
                # declined the fast path but the underlying paper is
                # still there. Never claim "not in the local corpus" for
                # a paper we just proved IS there.
                # ``doi_scope_filtered`` narrows it further (gr653528
                # review): the resolved ref failed this call's ref-level
                # filters (unread/ingest/id bounds, a dispatch-resolved
                # cohort, has_fulltext, tag exclusions) — say the filters
                # excluded it, not that no block matched.
                reason = (
                    " — the filters on this call (read-state, ingest or id "
                    "bounds, a resolved cohort) excluded it from the results."
                    if result.doi_scope_filtered
                    else " — the search above just found no matching block for it."
                )
                return Response(
                    body=body + "\n\nThis DOI is already in the local corpus as "
                    f"{result.doi_resolved_id!r}"
                    + reason
                    + render_next_section(
                        [
                            (
                                f"{render_verb('get', None, id=str(result.doi_resolved_id))}",
                                "open the paper record directly",
                            ),
                        ]
                    )
                    + year_notice
                    + exclude_notice
                )
            if doi_re_match is not None:
                doi = doi_re_match.group(1)
                body += "\n\nThis DOI is not in the local corpus. "
                body += (
                    "Pull it into the corpus via the paper-stub + "
                    "Unpaywall/arXiv/S2 fetcher pipeline:"
                )
                # The old headline recovery here was
                # ``put(kind='finding', cited_in='doi:{doi}', ...)`` —
                # ``FindingHandler._resolve_cited_in`` explicitly rejects a
                # bare ``doi:`` (only corpus handles resolve), so it failed
                # 100% of the time. The DOI has to become a real paper stub
                # — and get fetched/ingested — before any chunk exists for
                # ``cited_in`` to point at; step 2 stays a template (no
                # slug exists yet to interpolate). Also dropped the
                # ``scope={'...': '...'}`` ellipsis dict the old template
                # carried — scope is optional on ``put(kind='finding')``
                # and an unfilled ellipsis literal silently writes garbage
                # into the dedup/filter field if pasted verbatim.
                body += render_next_section(
                    [
                        (
                            f"{render_verb('put', 'paper', doi=str(doi))}",
                            "mint a stub for this DOI — the fetcher "
                            "(Unpaywall/arXiv/S2) tries an OA pull next pass",
                        ),
                        (
                            'create {"path": "finding/put", "title": "<short claim>", "body": "<claim + setup>", "cited_in": "<slug-once-fetched>~0"}',
                            "once the stub is ingested, register the claim "
                            "against its first chunk — cited_in wants a "
                            "corpus chunk handle, not a bare 'doi:'",
                        ),
                        (
                            'search {"view": "stubs"}',
                            "list stub backlog the fetcher will work on",
                        ),
                    ]
                )
            else:
                if result.scope and _or_retry(q, 1):
                    # Under a single-paper scope the legs already retried
                    # every term OR-ed (gr510534), so "widen the net"
                    # means different terms, not more of the same page.
                    body += (
                        f"\n\nscope={result.scope!r} is a single paper — "
                        "every query term was already retried individually "
                        "and none matched; try different terms, or drop "
                        "scope= to search the whole corpus."
                    )
                body += render_next_section(
                    [
                        (
                            f"{
                                render_verb(
                                    'search',
                                    kind,
                                    q=q,
                                    args=result.cohort_args,
                                    **result.cohort_kwargs,
                                    page_size=50,
                                )
                            }",
                            "widen the lexical net" + cohort_note,
                        ),
                        (
                            'get {"path": "skill/get", "id": "precis-search-help"}',
                            "broad retrieval: add queries=/answers= "
                            "rephrasings so a missed phrasing still hits",
                        ),
                    ]
                )
            return Response(body=body + year_notice + exclude_notice)

        total = result.total
        broad = result.broad

        # Hits arrive sorted by RRF fused rank — best first. The
        # raw fused number is, in absolute terms, a 1/(k+rank)
        # staircase that doesn't reflect query strength — but
        # every other block-level handler (web, think, markdown,
        # plaintext, conversation, python) renders the same value
        # as ``(score=X.XXXX)``, so paper opting out left agents
        # with a kind-specific shape inconsistency. The MCP critic
        # flagged this 2026-05-02; aligning here at cost of one
        # potentially-misleading float per hit, balanced by uniform
        # downstream parsing across kinds.
        # Round-2 picky 2026-05-31: stripped to two columns —
        # ``{handle, chunk_keywords}``. Score is internal-only
        # (it determines RRF order, which is the row order;
        # surfacing the float adds no signal once the rows are
        # already sorted). Title was dropped because the agent has
        # ``get(kind='paper', id='<handle-slug>')`` for the full
        # title + meta; spending 30-60 chars per row on the same
        # title for repeated hits on the same paper is wasteful.
        # The cluster-context hint (Phase E, once segmentation
        # lands) will be a single trailing line rather than a
        # per-row column.
        paper_rows = result.unique_per == "paper"
        if paper_rows:
            # "N papers of M matched (K chunk hits)" — M is the distinct-ref
            # count, K the chunk-hit universe (``result.total``). When the
            # executed mode had no honest denominator (semantic, multi-leg
            # broad) both are None and the plain count renders.
            head = format_search_headline(
                n_returned=len(hits),
                total=result.paper_total,
                noun="paper",
                query=q,
            )
            if total is not None:
                head += f"  ({total} chunk hits)"
        else:
            head = format_search_headline(
                n_returned=len(hits),
                total=total,
                noun="block hit",
                query=q,
            )
        # Each hit renders as a TOON row with its own per-chunk KeyBERT
        # keywords (from ``chunks.keywords``). Per-chunk keywords carry
        # the "what's in this specific chunk" signal directly — the
        # earlier segment-level excerpt sub-line had to go via a
        # central-sentence picker that produced too much noise.
        table_rows: list[dict[str, str]] = []
        ref_sizes = result.ref_sizes
        for block, ref, score in hits:
            slug = ref.slug or "???"
            if score == float("inf"):
                # gr244679 fix bar item 2: a row injected by the title/DOI
                # record introducer (``_inject_title_matches`` / the
                # bare-DOI short-circuit — both stamp this exact sentinel,
                # see the module-level ``float('inf')`` grep) is the PAPER
                # record itself, not an ordinary body-chunk hit — a
                # reordered *pre-existing* hit keeps its real score, so
                # this branch only ever fires for a genuinely-promoted
                # match. Render the paper's own (``pa``) handle and a
                # one-line citation instead of a chunk handle plus that
                # chunk's keywords: even with gr244679's card preference
                # making the representative block legible, a "handle +
                # keyword soup" row still reads as a body hit rather than
                # the record the callout above already named — this makes
                # the row itself recognizably the paper.
                handle = (
                    handle_registry.try_format(ref.kind, ref.id)
                    or ref.slug
                    or f"{ref.kind}:{ref.id}"
                )
                authors = _format_authors(ref.authors) or "(authors unknown)"
                year = ref.year if ref.year is not None else "n.d."
                title_disp = title_md(ref.title) if ref.title else "(untitled)"
                kw_display = f"{authors} ({year}). {title_disp}"
            else:
                # the computed chunk handle (``pc<chunk_id>``) is the
                # one address form; fall back to the legacy ``slug~pos``
                # only for a kind with no chunk code.
                handle = (
                    handle_registry.try_format(ref.kind, block.id, chunk=True)
                    or f"{slug}~{block.ord}"
                )
                kw_list = block.keywords or []
                if kw_list:
                    kw_display = ", ".join(kw_list[:5])
                else:
                    chunk_text = _scrub_block_text(block.text)
                    kw_display = _chunk_keywords_or_caption(chunk_text)
            # Prefix, not a third column: the flag is rare (most
            # papers are unchecked) so a dedicated column would render
            # an empty cell on ~every row for no benefit — pure token
            # cost against precis's terse-table convention throughout
            # this renderer (see the round-2-picky note above pruning
            # this table to two columns already). ``handle`` itself
            # stays untouched — it's the literal string the agent
            # pastes into ``get(id=...)``; prefixing it would corrupt
            # that contract.
            flag = _retraction_flag(ref)
            if flag:
                kw_display = f"{flag} — {kw_display}" if kw_display else flag
            # Supplementary information cites as its parent (si-attachments
            # ruling 3): name the parent so the agent cites it, not the SI.
            si_parent = (ref.meta or {}).get("si_parent")
            if ref.pdf_role == "supplement" and isinstance(si_parent, dict):
                parent_cite = si_parent.get("cite_key") or si_parent.get("ref_id")
                si_note = f"SI of {parent_cite} — cite as {parent_cite}"
                kw_display = f"{si_note}: {kw_display}" if kw_display else si_note
            row = {
                "handle": handle,
                "chunk_keywords": kw_display,
                "size": (
                    size_cell(ref_sizes.get(ref.id, 0))
                    if score == float("inf")
                    else size_cell(len((block.text or "").encode("utf-8")))
                ),
            }
            if paper_rows:
                # ``more`` counts the paper's additional hits in the fused
                # pool beyond the one shown — "+3" reads as three further
                # matching chunks; a promoted record row (no real pool hit)
                # and a single-hit paper both render an empty cell.
                extra_hits = (
                    0
                    if score == float("inf")
                    else result.paper_ref_counts.get(ref.id, 1) - 1
                )
                row["more"] = f"+{extra_hits}" if extra_hits > 0 else ""
                # gr608579: a paper-mode row IS the paper, so it carries
                # the paper's identity — ``pa<id> <cite_key>``, year and
                # the (clipped) title — next to the best chunk's handle.
                # Without it a hit on a titleless references chunk left
                # the caller with a bare pc handle and no way to name or
                # cite the paper it belongs to.
                pa = handle_registry.try_format(ref.kind, ref.id) or (
                    f"{ref.kind}:{ref.id}"
                )
                row["paper"] = f"{pa} {ref.slug}" if ref.slug else pa
                row["year"] = str(ref.year) if ref.year is not None else "n.d."
                # ``title_md_clip``, not a hard ``[:70]`` char slice —
                # a cut inside a ``$…$``/``*…*`` span would leave a
                # dangling marker that renders as literal noise (or
                # pairs with a later ``$`` as fake math); the clip drops
                # the whole span instead.
                row["title"] = title_md_clip(title_md(ref.title), 70) or "(untitled)"
            table_rows.append(row)
        rendered_table = render_agent_table(
            table_rows,
            schema=(
                ["handle", "more", "paper", "year", "title", "chunk_keywords", "size"]
                if paper_rows
                else ["handle", "chunk_keywords", "size"]
            ),
        )
        body = (
            head
            + year_notice
            + exclude_notice
            + _render_title_callout(
                result.title_matches,
                label="DOI match" if result.doi_match else "Title match",
            )
            + "\n\n"
            + rendered_table
        )

        # Steering affordance — when more hits exist than we returned,
        # surface the narrowing paths explicitly. Without this trailer a
        # 7B caller seeing ``# 100 of 101`` often reads the header as
        # "this is everything" and stops short of hit #101. (MCP critic
        # MAJOR — search has no continuation affordance when capped.)
        # Paging is deliberately not offered: the verb refuses ``page=``
        # (gr530420), and a "next page" of a ranked list is a random bag
        # anyway — steering (scope= / tighter q= / the chunk drill) beats
        # paging (gr634204).
        #
        # Single ``Next:`` trailer for the whole search response.
        # Order (most actionable first):
        #   1. Drill-into-chunk: ``get(kind='paper', id=<handle>)`` —
        #      teaches that every handle in the table is a valid id.
        #   2. Narrow-to-paper via ``scope=`` (multi-paper case).
        #   3. Drill to the per-chunk view (paper-row mode only).
        #   4. Salient-term refinement.
        # Round-2 picky 2026-05-30: previous code emitted two
        # separate ``Next:`` blocks back-to-back; merging keeps the
        # response shape consistent across kinds.
        nav: list[tuple[str, str]] = []
        # A title match is the strongest answer this response carries —
        # lead the trailer with the paper itself, above the block-hit
        # drill-in, so "is <title> in the corpus?" resolves in one call.
        if result.title_matches:
            top_paper = result.title_matches[0][0]
            nav.append(
                (
                    f"{render_verb('get', kind, id=str(top_paper), view='toc')}",
                    "open the matched paper — TOC reading entry point"
                    if result.doi_match
                    else "open the title-matched paper — TOC reading entry point",
                )
            )
        # Point at the first row the table shows by its chunk handle. A
        # promoted record row (``float('inf')`` sentinel) renders its
        # ``pa`` handle, so its representative card's ``pc`` handle never
        # appears above — suggesting it read as "paste a handle above"
        # but named one that isn't there (gr460035).
        chunk_rows = [h for h in hits if h[2] != float("inf")]
        if chunk_rows:
            block0, ref0, _score0 = chunk_rows[0]
            first_handle = (
                handle_registry.try_format(ref0.kind, block0.id, chunk=True)
                or f"{ref0.slug or '???'}~{block0.ord}"
            )
            # The search-to-chunk teaching point is the focused-context
            # read (gr621056): a body-chunk handle opens the eye on its
            # own cluster — the hit verbatim, neighbours as previews —
            # so context needs no whole-paper TOC detour. Two cases
            # keep the verbatim get: a card-variant hit (ord<0 sits in
            # no cluster) and a code-less kind's ``slug~ord`` fallback
            # (no universal handle, no eye door).
            if handle_registry.parse(first_handle) is not None and block0.ord >= 0:
                # In paper rows the first column is the best chunk and the
                # paper's own handle sits in the ``paper`` column. The call
                # below names the kind next to a chunk handle, which reads
                # as "this handle is the paper" (T6 trial: an assistant
                # reported the chunk handles as the papers), so the label
                # says which is which.
                paste = "paste any handle above"
                if paper_rows:
                    paste = (
                        f"paste any {first_handle[: handle_registry.CODE_LEN]}<N>"
                        " handle above: each is a chunk, its paper is in the"
                        " paper column"
                    )
                nav.append(
                    (
                        f"{render_verb('get', None, id=str(first_handle), extent='fisheye')}",
                        "read a hit with its surrounding context "
                        f"({paste}; drop extent= for the block alone)",
                    )
                )
            else:
                nav.append(
                    (
                        f"{render_verb('get', None, id=str(first_handle))}",
                        "read the full text of any hit (paste any handle above)",
                    )
                )

        # Singleton-hit special case (MCP critic MINOR-$): when
        # ``len(hits) == 1`` the nav's steering rows are 100 % redundant —
        # the scope suggestion narrows to the only hit's own paper (a
        # no-op), and the salient-term suggestion is moot when the caller
        # already has a tight match. No continuation row is offered at
        # all: the old "restart at page 1 with a bigger page_size" row
        # advertised ``page=1``, which the verb refuses like any other
        # page (gr634204).
        # Broad mode: gate on the fused-aware signal (the candidate list
        # extended past this page's slice), not the lexical count — and
        # echo queries=/answers=/per_paper= into every remaining hint, or
        # a caller following the trailer would land on the *single-leg*
        # path: a different ordering with duplicates and gaps. They merge
        # into the ONE ``args={…}`` the cohort keys already ride — the
        # lists are ≤8 short strings each (leg cap), so rendering them
        # verbatim stays compact.
        hint_args = dict(result.cohort_args)
        if broad:
            if result.extra_queries:
                hint_args["queries"] = result.extra_queries
            if result.hyde_answers:
                hint_args["answers"] = result.hyde_answers
            if result.per_paper_cap is not None:
                hint_args["per_paper"] = result.per_paper_cap
        # The same-search hints must echo the caller's scope=/mode= —
        # dropping them silently substitutes global hybrid retrieval.
        # ``unique_per`` is NOT echoed here: the one hint that changes it
        # (the chunk drill below) sets it explicitly, and an omitted knob
        # re-resolves to the same shape on the next call.
        # More-hint gate (gr311338): prefer the exact ``total`` when the
        # mode produced one; fall back to the probe-based ``*_has_more``
        # signal when it didn't (broad fusion, or mode='semantic' single-
        # leg) rather than defaulting to "no more" — see
        # ``single_page_has_more``'s docstring on :class:`BlockSearchResult`.
        # Paper mode's probe already ran on the collapsed paper list, so
        # ``broad_has_more`` is exact at paper granularity — use it over
        # ``total``, which counts chunk hits there, not papers.
        if paper_rows or broad:
            more_available = result.broad_has_more
        elif total is not None:
            more_available = total > len(hits)
        else:
            more_available = result.single_page_has_more
        if more_available and kind == "paper":
            nav.append(
                (
                    f"{
                        render_verb(
                            'search',
                            'paper',
                            q=q,
                            view='toc',
                            args=hint_args,
                            **result.cohort_kwargs,
                            scope=result.scope,
                            mode=result.mode,
                            page_size=result.page_size,
                        )
                    }",
                    "navigate keyword clusters in the retrieved pool" + cohort_note,
                )
            )
        if more_available and len(hits) != 1:
            # scope by the top hit's paper record handle.
            top_handle = (
                handle_registry.format_handle("paper", hits[0][1].id) if hits else None
            )

            if result.scope is None and top_handle is not None:
                # ``top_handle`` (pa<id>) is a real, resolvable
                # handle — but the results table above only ever
                # prints chunk handles (``pc<id>``); nothing on the
                # page lets the reader confirm what paper it names
                # (same defect class as the fixed pc<id>+1..3 gripe
                # — a correct-but-unverifiable hint). Name the paper
                # by title in the description column so the hint is
                # checkable at a glance without a follow-up call.
                top_title = (
                    title_md(hits[0][1].title) if hits[0][1].title else "(untitled)"
                )
                if len(top_title) > 60:
                    top_title = top_title[:57] + "..."
                nav.append(
                    (
                        f"{render_verb('search', kind, q=q, scope=str(top_handle))}",
                        f"narrow to blocks inside {top_handle} ({top_title})",
                    )
                )
            if paper_rows:
                # The drill door: paper rows collapse every hit behind
                # a ``+N`` counter — offer the per-chunk view so a
                # caller who wanted per-passage granularity isn't
                # stuck on the summary shape. ``unique_per`` rides
                # the hint itself, not ``context_suffix``.
                nav.append(
                    (
                        f"{
                            render_verb(
                                'search',
                                kind,
                                q=q,
                                args=hint_args,
                                **result.cohort_kwargs,
                                scope=result.scope,
                                mode=result.mode,
                                unique_per='chunk',
                            )
                        }",
                        "see every matching chunk, one row per hit" + cohort_note,
                    )
                )
            # Supply a paste-ready query when the top hit has a new keyword.
            # Otherwise put the placeholder inside the query string.
            from precis.utils.keyword_toc import clean_keyword

            candidates = [
                clean_keyword(k)
                for k in (getattr(hits[0][0] if hits else None, "keywords", None) or [])
            ]
            term = next((k for k in candidates if k and k not in q.lower()), None)
            if term is None:
                tightened_q = f"{q} <salient term>"
                tighten_note = (
                    "tighten the query with a hit-specific token "
                    "(replace <salient term> with one)"
                )
            else:
                tightened_q = f"{q} {term}"
                tighten_note = "tighten the query with the top hit's keyword"
            nav.append(
                (
                    f"{
                        render_verb(
                            'search',
                            kind,
                            q=tightened_q,
                            args=hint_args,
                            **result.cohort_kwargs,
                            scope=result.scope,
                            mode=result.mode,
                        )
                    }",
                    tighten_note + cohort_note,
                )
            )
            # Discoverability: teach the broad / high-recall path
            # from a plain search. Only when this *was* a simple
            # call (no queries=/answers=/per_paper=), so broad-mode
            # callers aren't nagged. Full mechanics in the skill.
            if (
                not result.extra_queries
                and not result.hyde_answers
                and result.per_paper_cap is None
            ):
                nav.append(
                    (
                        'get {"path": "skill/get", "id": "precis-search-help"}',
                        "broaden recall: fuse rephrasings + "
                        "hypothetical answers (queries=/answers=)"
                        + (
                            " (hybrid paper search accepts queries= without q=)"
                            if kind == "paper"
                            else ""
                        )
                        + (
                            ""
                            if paper_rows
                            else " and spread across papers (per_paper=)"
                        ),
                    )
                )

        # Render the trailer whenever any nav item was collected. This
        # sits at function scope on purpose: it used to be nested inside
        # the ``len(hits) != 1`` branch, which silently dropped the
        # singleton-hit hint (and the "read the full text" hint for
        # fully-shown result sets) — a single ``Next:`` trailer for the
        # whole response, per the ordering documented above.
        if nav:
            body += render_next_section(nav)

        return Response(body=body)


__all__ = [
    "_BROAD_LEG_CAP",
    "BlockSearchResult",
    "BylineSearch",
    "FusedBlockSearch",
    "PaperSearchResultRenderer",
    "_apply_retraction_downrank",
    "_dedup_card_hits",
    "_normalise_exclude_slug",
    "_retraction_flag",
]
