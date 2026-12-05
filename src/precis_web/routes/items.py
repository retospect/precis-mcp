"""``/items`` — retired into the unified Drive surface (WS1a).

The cross-kind search + facet + presenter engine this module built
(the unified item view) is now served at
``/drive`` (``routes/drive.py``), grafted onto Drive's folder tree +
CRUD + per-row actions per
the web-UI rationalization's Drive workstream. This
module keeps the ``/items`` path alive as a redirect (old bookmarks,
saved searches, in-flight links) — WS1b/WS4 own its final retirement,
not this slice.

The query-independent helpers below (``_DEFAULT_SOURCE_KINDS``,
``_parse_date``, ``_run_search``, ``_recent_rows``, ``_folder_options``,
``_PAGE_SIZE``) are unit-tested directly and imported by
``routes/drive.py`` as the reusable engine — kept here rather than
duplicated. The tag-filter spelling itself lives with the filter
parser: :func:`precis.store._tag_filter.tag_filter_string`.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from precis.handlers._paper_search import _representative_block_for_ref
from precis.store._mappers import SEMANTIC_DISTANCE_FLOOR
from precis.store._tag_filter import tag_filter_string
from precis_web.deps import get_store
from precis_web.drive_redirects import folded_redirect
from precis_web.item_view import COMPONENT_BADGE_SPECS, item_row, tag_display_label
from precis_web.routes.flags import FLAG_NAMESPACE, FLAG_VALUE_LIST

if TYPE_CHECKING:
    from precis.store.store import Store

router = APIRouter(prefix="/items", tags=["items"])
log = logging.getLogger(__name__)


#: Default kind set when the query doesn't name any — the block-searchable
#: kinds: ingested documents, cached external answers, and the authored /
#: reflective notes (``memory`` — the reviewer digests and the dream
#: ``DREAM:*`` speculations, whose ``memory_body`` chunk is embedded like a
#: source doc), and the captured conversations (``conv`` — the Discord /
#: Slack bridge threads and AI follow-up discussions, each turn an embedded
#: body chunk). Kinds with no embedded chunks contribute nothing, so an
#: over-broad list is harmless; the coupled taxonomy audit will formalise
#: this set.
_DEFAULT_SOURCE_KINDS: tuple[str, ...] = (
    "paper",
    "patent",
    "datasheet",
    "cfp",
    "pres",
    "web",
    "wikipedia",
    "news",
    "youtube",
    "perplexity-reasoning",
    "perplexity-research",
    "websearch",
    "semanticscholar",
    "oracle",
    "math",
    "memory",
    "conv",
)

#: Design browsing choices. pcb/component/material predate artifact
#: placement; se declares artifact but belongs in this bucket by Reto's
#: ruling. Drive partitions categories before rendering so se has one home.
#: Do not fold these into Sources: designs are operator-authored work, not
#: collected/ingested documents. This is a UI grouping, not a new placement
#: value or inferred provenance.
_DESIGN_KINDS: tuple[str, ...] = ("pcb", "component", "material", "se")

#: Results per page — shared by the /drive + /items browse and search
#: lists. Large by design: this is a self-hosted daily-use tool where
#: scanning a long queue in one page (e.g. the "Stubs (to get)" download
#: queue) beats clicking through many short pages. Per-row work is all
#: batched (one query each for flags/chunks/tags/identifiers), so a wide
#: page stays cheap.
_PAGE_SIZE = 100


def _parse_date(raw: str) -> datetime | None:
    """Parse a ``since=``/``until=`` box into a tz-aware datetime, or None.

    Invalid input degrades to None (the filter is simply not applied) —
    a browse box shouldn't 500 on a half-typed date.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def _se_summaries_bulk(store: Store, ref_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Per-``se``-design level/block/bound-structure summary, batched over
    ``ref_ids`` (the page's ``se`` rows only) in one query — the same
    columns ``routes/design.py``'s ``_levels`` reads per block (never
    geometry), aggregated to one row per design since a Drive row has
    space for a badge, not a tree. Empty input skips the query."""
    if not ref_ids:
        return {}
    from precis_web.routes.design import se_tables_present

    if not se_tables_present(store):  # the se plugin is not installed
        return {}
    sql = """
        SELECT ref_id,
               count(*)                                                AS n_blocks,
               bool_or(envelope IS NOT NULL)                            AS has_l1,
               bool_or(dof IS NOT NULL OR objectives IS NOT NULL
                       OR process_overrides IS NOT NULL)                AS has_l2,
               bool_or(bound_kind IS NOT NULL)                          AS has_l3,
               count(*) FILTER (WHERE bound_kind = 'structure')         AS n_bound
          FROM se_blocks
         WHERE ref_id = ANY(%s) AND retired_at IS NULL
         GROUP BY ref_id
    """
    with store.pool.connection() as conn:
        rows = conn.execute(sql, (ref_ids,)).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for ref_id, n_blocks, has_l1, has_l2, has_l3, n_bound in rows:
        level = "L3" if has_l3 else "L2" if has_l2 else "L1" if has_l1 else "L0"
        out[int(ref_id)] = {
            "level": level,
            "blocks": int(n_blocks),
            "bound_structures": int(n_bound),
        }
    return out


def _structure_summaries_bulk(
    store: Store, ref_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Per-``structure`` atom/run/energy-ladder summary, batched over
    ``ref_ids`` — the same three facts ``routes/structure.py``'s
    ``_list_rows`` shows per row, three small queries here restricted to
    this page's ids instead of one query per every live structure. Empty
    input skips all three queries."""
    if not ref_ids:
        return {}
    with store.pool.connection() as conn:
        atom_rows = conn.execute(
            "SELECT ref_id, count(*) FROM struct_atoms "
            "WHERE ref_id = ANY(%s) AND retired_version IS NULL "
            "GROUP BY ref_id",
            (ref_ids,),
        ).fetchall()
        run_rows = conn.execute(
            "SELECT ref_id, count(*) FROM struct_runs "
            "WHERE ref_id = ANY(%s) GROUP BY ref_id",
            (ref_ids,),
        ).fetchall()
        last_rows = conn.execute(
            "SELECT DISTINCT ON (ref_id) ref_id, energy, fidelity "
            "FROM struct_runs "
            "WHERE ref_id = ANY(%s) AND status = 'succeeded' "
            "AND energy IS NOT NULL "
            "ORDER BY ref_id, id DESC",
            (ref_ids,),
        ).fetchall()
    out: dict[int, dict[str, Any]] = {
        int(rid): {"atoms": 0, "runs": 0, "last_energy": None, "last_fidelity": None}
        for rid in ref_ids
    }
    for rid, n in atom_rows:
        out[int(rid)]["atoms"] = int(n)
    for rid, n in run_rows:
        out[int(rid)]["runs"] = int(n)
    for rid, energy, fidelity in last_rows:
        out[int(rid)]["last_energy"] = float(energy)
        out[int(rid)]["last_fidelity"] = fidelity
    return out


def _component_summaries_bulk(
    store: Store, ref_ids: list[int]
) -> dict[int, dict[str, Any]]:
    """Current value of the Drive-row badge specs
    (:data:`precis_web.item_view.COMPONENT_BADGE_SPECS`) per component,
    batched over ``ref_ids`` — one ``component_spec_values`` query,
    ``DISTINCT ON`` per ``(component_ref_id, spec_id)`` picking the current
    value the same way ``store/_component_ops.py``'s ``_CURRENT_ORDER``
    does for a single component. Empty input skips the query."""
    if not ref_ids:
        return {}
    sql = """
        SELECT DISTINCT ON (component_ref_id, spec_id)
               component_ref_id, spec_id, value_text
          FROM component_spec_values
         WHERE component_ref_id = ANY(%s) AND spec_id = ANY(%s)
         ORDER BY component_ref_id, spec_id, as_of DESC NULLS LAST, created_at DESC
    """
    with store.pool.connection() as conn:
        rows = conn.execute(sql, (ref_ids, list(COMPONENT_BADGE_SPECS))).fetchall()
    out: dict[int, dict[str, Any]] = {}
    for rid, spec_id, value_text in rows:
        out.setdefault(int(rid), {})[spec_id] = value_text
    return out


def _design_facts_bulk(store: Store, refs: list[Any]) -> dict[int, dict[str, Any]]:
    """Batched per-kind design facts for the ``se``/``structure``/
    ``component`` Drive-row presenters (``item_view.py``'s
    ``SePresenter``/``StructurePresenter``/``ComponentPresenter``) — one
    query per kind actually present among ``refs`` (never fired for a page
    with none of the three), keyed by ref id so :func:`item_row` can pass
    each ref its own facts dict. ``pcb``/``material``/``figure`` need no
    query at all (their facts live on ``ref.meta``, already loaded per
    ref), so they're not in here."""
    by_kind: dict[str, list[int]] = {}
    for r in refs:
        by_kind.setdefault(getattr(r, "kind", ""), []).append(r.id)
    out: dict[int, dict[str, Any]] = {}
    out.update(_se_summaries_bulk(store, by_kind.get("se", [])))
    out.update(_structure_summaries_bulk(store, by_kind.get("structure", [])))
    out.update(_component_summaries_bulk(store, by_kind.get("component", [])))
    return out


#: Kinds the title pin covers — what the paper title introducer
#: (``search(kind='paper')``) always covered; other kinds' titles are
#: not paper titles and are not worth a full ``refs`` scan.
_TITLE_PIN_KINDS = frozenset({"paper"})


def _could_be_title(q: str) -> bool:
    """A paper title is a phrase: at least 3 words and 15 characters."""
    q = q.strip()
    return len(q) >= 15 and len(q.split()) >= 3


def _pin_title_matches(
    store: Store,
    hits: list[tuple[Any, Any, float]],
    *,
    q: str,
    kinds: list[str],
) -> tuple[list[tuple[Any, Any, float]], set[int]]:
    """Pin refs whose *title* nearly is ``q`` ahead of the fused chunk hits.

    The same trigram title-introducer ``search(kind='paper')`` runs via
    :meth:`FusedBlockSearch._inject_title_matches` — one matcher,
    ``store.find_refs_by_title_similarity``, here scoped to the whole
    selected kind set rather than one kind. The cross-kind primitive
    never reads the title/abstract card (``ord >= 0`` chunks only) and
    FTS strips a title query down to content words, so an exact-title
    query can lose its own paper to content-dense bodies of other refs
    (gr537785).

    Shapes mirror ``_inject_title_matches``: a matched ref already among
    the hits is *reordered* to the front, not duplicated; one with no
    hit gets its representative block (the title/abstract card, else the
    first body chunk — ``_representative_block_for_ref``), and a stub
    with no block at all still pins — for a title query the record IS
    the answer. Returns ``(hits, pinned_ref_ids)``; ``pinned_ref_ids``
    names the refs moved/injected to the front so the row builder can
    keep their ``has_chunks`` badges honest (a chunk hit is ingested by
    definition; a pinned stub is not). Best-effort: any lookup hiccup
    returns ``hits`` unchanged.
    """
    paper_kinds = [k for k in kinds if k in _TITLE_PIN_KINDS]
    # The trigram lookup scans ``refs`` per row (no index), so only pay
    # for it where a title can plausibly be the query.
    if not paper_kinds or not _could_be_title(q):
        return hits, set()
    try:
        matches = store.find_refs_by_title_similarity(kinds=paper_kinds, q=q, limit=3)
        if not matches:
            return hits, set()
        match_ids = [rid for rid, _sim in matches]
        existing = {h[1].id: h for h in hits}
        refs_map = store.fetch_refs_by_ids(
            [rid for rid in match_ids if rid not in existing]
        )
        front: list[tuple[Any, Any, float]] = []
        for rid in match_ids:
            if rid in existing:
                front.append(existing[rid])
                continue
            ref = refs_map.get(rid)
            if ref is None:
                continue
            front.append((_representative_block_for_ref(store, rid), ref, float("inf")))
        if not front:
            return hits, set()
        front_ids = {h[1].id for h in front}
        rest = [h for h in hits if h[1].id not in front_ids]
        return front + rest, front_ids
    except Exception:  # pragma: no cover — relevance aid, never fatal
        log.warning("drive search: title pin failed for %r", q, exc_info=True)
        return hits, set()


def _run_search(
    store: Store,
    embedder: Any,
    *,
    kinds: list[str],
    q: str,
    sort: str,
    since: datetime | None,
    until: datetime | None,
    tags: list[str],
    offset: int,
    tag_kinds: list[str] | None = None,
    fetch_all: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Blocking search + row-build; runs in a worker thread.

    Embeds the query once (degrading to lexical if the embedder is
    absent or warming), runs the cross-kind primitive filtered by the
    selected ``tags``, then batches the flag/tag state for the whole page.
    Over-fetches one extra hit past ``_PAGE_SIZE`` to probe "has next
    page" without a separate count query; returns ``(rows, has_next)``.

    ``tag_kinds`` is the ref-kind set pinned onto each row's tag-chip
    ``/drive?tag=`` links (defaults to ``kinds`` — the search scope) so
    every chip on a page pins one consistent scope; the caller passes
    the listing's ``tag_row_kinds`` when a supplementary query ran on a
    narrower set.

    ``fetch_all`` (Drive tree layout) requests the whole fused set at
    offset zero, bounded by the number of live refs of the selected kinds.
    A lexical count cannot bound semantic-only matches. One hit per ref
    makes the live-ref count a safe upper bound; root pagination then owns
    slicing and the next-page probe.
    """
    query_vec = None
    if embedder is not None:
        try:
            query_vec = embedder.embed_one(q)
        except Exception:
            query_vec = None
    if not fetch_all:
        limit = _PAGE_SIZE + 1
        eff_offset = offset
        flat_page = True
    else:
        # Browse counts add visibility/noise filters that the chunk search
        # does not share. Count all live refs here to avoid under-fetching.
        with store.pool.connection() as conn:
            count = conn.execute(
                "SELECT count(*) FROM refs WHERE kind = ANY(%s) AND retired_at IS NULL",
                (kinds,),
            ).fetchone()
        limit = max(int(count[0]) if count else 0, 1)
        eff_offset = 0
        flat_page = False
    hits = store.chunks.search_chunks_across_kinds(
        kinds=kinds,
        q=q,
        query_vec=query_vec,
        sort=sort,
        since=since,
        until=until,
        tags=tags or None,
        limit=limit,
        offset=eff_offset,
        max_distance=SEMANTIC_DISTANCE_FLOOR,
    )
    # Title introducer, same gate as the single-kind paper search (first
    # page, unfiltered): an exact-title query pins the paper's record
    # first (gr537785) — a tag/date facet is a deliberate filter, so it
    # bounds the pin the way ``scope=``/``after=`` bound the MCP one.
    pinned_ids: set[int] = set()
    if eff_offset == 0 and not tags and since is None and until is None:
        hits, pinned_ids = _pin_title_matches(store, hits, q=q, kinds=kinds)
    has_next = len(hits) > _PAGE_SIZE if flat_page else False
    hits = hits[:_PAGE_SIZE] if flat_page else hits
    ref_ids = [ref.id for _, ref, _ in hits]
    flag_state = store.ref_tag_values(ref_ids, FLAG_NAMESPACE, FLAG_VALUE_LIST)
    tags_bulk = store.ref_tags_bulk(ref_ids)
    idents = store.paper_identifiers(ref_ids)
    summaries = store.chunks.chunk_summaries_bulk(
        [(ref.id, block.ord) for block, ref, _ in hits if block is not None]
    )
    design_facts = _design_facts_bulk(store, [ref for _, ref, _ in hits])
    # A search hit matched a chunk, so the ref is ingested by definition —
    # except a title-pinned row, whose ref may be a bare stub (or a
    # card-only ref): probe the pinned ids for a real body chunk.
    pinned_body = (
        store.refs_with_body_chunks(sorted(pinned_ids)) if pinned_ids else set()
    )
    rows = [
        item_row(
            ref,
            block,
            score,
            flag_state.get(ref.id, set()),
            ref_kinds=kinds if tag_kinds is None else tag_kinds,
            has_chunks=(ref.id in pinned_body if ref.id in pinned_ids else True),
            tags=tags_bulk.get(ref.id),
            identifier=idents.get(ref.id),
            summary=(summaries.get((ref.id, block.ord)) if block is not None else None),
            design=design_facts.get(ref.id),
        )
        for block, ref, score in hits
    ]
    return rows, has_next


def _rows_for_refs(
    store: Store, refs: list[Any], *, tag_kinds: list[str]
) -> list[dict[str, Any]]:
    """The shared row-build tail every no-query list converges on:
    flags, body-chunk presence, tags, paper identifiers and the design
    facts batched once per page (never per-row), then one ``item_row``
    per ref. ``_recent_rows`` and the todo ``queue=doable`` preset share
    it so a Drive row renders identically whichever list produced it."""
    ref_ids = [r.id for r in refs]
    flag_state = store.ref_tag_values(ref_ids, FLAG_NAMESPACE, FLAG_VALUE_LIST)
    ingested = store.refs_with_body_chunks(ref_ids)
    tags_bulk = store.ref_tags_bulk(ref_ids)
    idents = store.paper_identifiers(ref_ids)
    design_facts = _design_facts_bulk(store, refs)
    return [
        item_row(
            r,
            None,
            0.0,
            flag_state.get(r.id, set()),
            ref_kinds=tag_kinds,
            has_chunks=r.id in ingested,
            tags=tags_bulk.get(r.id),
            identifier=idents.get(r.id),
            design=design_facts.get(r.id),
        )
        for r in refs
    ]


def _doable_queue_rows(
    store: Store,
    *,
    under: list[int] | None,
    offset: int,
    tags: list[str] | None = None,
    tag_kinds: list[str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """The todo ``queue=doable`` preset's page (gr664410): doable leaf
    refs in the rotation's own order, through
    ``precis.todo.views._doable_rows`` — the very query
    ``search(kind='todo', view='doable')`` runs, so the Drive preset and
    the ``/todo`` workbench's doable panel can never diverge.

    ``under`` scopes the queue to those subtree roots (the Drive
    ``focus``/``serves`` facets; ``None`` is the global rotation, an
    empty list stays scoped and matches nothing). ``tags`` is the
    Drive ``tag=`` facet set — forwarded into the leaf filter
    (gr568264's ``build_tag_filter`` splice) so it narrows the queue
    *before* pagination; dropping it here would silently list every
    doable leaf under an active tag chip. Over-fetches
    ``offset + _PAGE_SIZE + 1`` so one query answers both the page and
    the ``has_next`` probe, then renders through the shared
    :func:`_rows_for_refs` tail."""
    from precis.todo.views import _doable_rows

    hits = _doable_rows(store, under=under, limit=offset + _PAGE_SIZE + 1, tags=tags)
    has_next = len(hits) > offset + _PAGE_SIZE
    page_hits = hits[offset : offset + _PAGE_SIZE]
    refs_by_id = store.fetch_refs_by_ids([h["id"] for h in page_hits])
    refs = [refs_by_id[h["id"]] for h in page_hits if h["id"] in refs_by_id]
    return _rows_for_refs(store, refs, tag_kinds=tag_kinds or ["todo"]), has_next


def _recent_rows(
    store: Store,
    kinds: list[str],
    tags: list[str],
    has_pdf: bool | None,
    folder_id: int | None,
    offset: int,
    *,
    has_chunks: bool | None = None,
    has_schedule: bool | None = None,
    has_external_id: bool | None = None,
    no_oa: bool | None = None,
    unfiled_only: bool = False,
    ref_ids: list[int] | None = None,
    deleted: bool = False,
    oldest: bool = False,
    created: bool = False,
    untried: bool = False,
    downloadable_first: bool = False,
    updated_since: datetime | None = None,
    viewer: str | None = None,
    tag_kinds: list[str] | None = None,
    fetch_all: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """The no-query landing: most-recently-*edited* source items, newest
    first (or most recently created when ``created=True``);
    ``recent_refs`` otherwise orders by ``updated_at``, so a re-worked draft
    bubbles up; or least-recently-edited first when ``oldest`` — the
    ``sort=oldest`` facet; or untried-attempts-first when ``untried`` — the
    ``sort=untried`` facet / the downloads queue's default), optionally
    narrowed by the tag chips, the stub
    filter (``has_pdf=False`` → only stubs, the "papers to get" queue), the
    fetchable-id filter (``has_external_id=True`` → only refs with a
    DOI/arXiv/S2 — paired with ``has_pdf=False`` by the "Stubs (to get)" queue
    so id-less, non-fetchable papers don't crowd it), the cooled no-OA
    filter (``no_oa=False`` — the same queue drops stubs every OA source has
    already said no to; they list in its manual-retrieval section instead), the
    ingested/chunk-less filter (``has_chunks`` — the "chunked"/"unchunked"
    state facet), the folder facet (``folder_id`` — one folder's direct
    children; only artifact kinds carry a ``parent_id``, so this is a no-op
    for pure source rows), ``unfiled_only`` (the default top-level view — hide
    anything filed into a folder, so a folder's contents live only inside it),
    the ``ref_ids`` allow-list (the ``/drive?cited_by=<draft>`` scope — a
    draft's papers-to-fetch set; an empty list restricts to nothing), and
    ``deleted`` (the "show deleted" toggle — soft-deleted refs instead of live
    ones). ``viewer`` is the web login the page is for: another owner's
    ``kind='profile'`` row never lists (gr490266, ``recent_refs(viewer=)``).
    Rows carry no preview (no query) — name, kind, when-edited, badges,
    tags, links, flags. ``tag_kinds`` is the ref-kind set pinned onto
    each row's tag-chip ``/drive?tag=`` links, defaulting to ``kinds``
    (see :func:`_run_search`). Returns
    ``(rows, has_next)`` via the same over-fetch-one-extra probe as
    :func:`_run_search`.

    ``fetch_all=True`` (Drive's ``layout=tree``, gr664408) returns the
    whole filtered set instead of the ``offset``/``_PAGE_SIZE`` window:
    the caller paginates by tree roots, so the row source must not cut
    a branch at the page boundary (which would promote the orphaned
    children to roots). Bounded by the exact filtered count — one
    ``count_recent_refs`` (the same ``_recent_refs_where`` filter, so
    count and set never diverge), then one full read. ``has_next`` is
    ``False``: root pagination recomputes it.
    """
    if fetch_all:
        total = store.count_recent_refs(
            kinds,
            tags=tags or None,
            has_pdf=has_pdf,
            has_chunks=has_chunks,
            has_schedule=has_schedule,
            has_external_id=has_external_id,
            no_oa=no_oa,
            parent_id=folder_id,
            unfiled_only=unfiled_only,
            ref_ids=ref_ids,
            deleted=deleted,
            viewer=viewer,
            updated_since=updated_since,
        )
        refs = store.recent_refs(
            kinds,
            tags=tags or None,
            has_pdf=has_pdf,
            has_chunks=has_chunks,
            has_schedule=has_schedule,
            has_external_id=has_external_id,
            no_oa=no_oa,
            parent_id=folder_id,
            unfiled_only=unfiled_only,
            ref_ids=ref_ids,
            deleted=deleted,
            oldest=oldest,
            created=created,
            untried=untried,
            downloadable_first=downloadable_first,
            viewer=viewer,
            updated_since=updated_since,
            limit=max(total, 1),
            offset=0,
        )
        return _rows_for_refs(store, refs, tag_kinds=tag_kinds or kinds), False
    refs = store.recent_refs(
        kinds,
        tags=tags or None,
        has_pdf=has_pdf,
        has_chunks=has_chunks,
        has_schedule=has_schedule,
        has_external_id=has_external_id,
        no_oa=no_oa,
        parent_id=folder_id,
        unfiled_only=unfiled_only,
        ref_ids=ref_ids,
        deleted=deleted,
        oldest=oldest,
        created=created,
        untried=untried,
        downloadable_first=downloadable_first,
        viewer=viewer,
        updated_since=updated_since,
        limit=_PAGE_SIZE + 1,
        offset=offset,
    )
    has_next = len(refs) > _PAGE_SIZE
    refs = refs[:_PAGE_SIZE]
    return _rows_for_refs(store, refs, tag_kinds=tag_kinds or kinds), has_next


# store stays Any: tests pass a hand-rolled fake narrower than Store
def _folder_options(store: Any) -> list[dict[str, Any]]:
    """Flat, indented folder list for the folder-facet ``<select>`` —
    the raw ``list_folders()`` edges walked depth-first (mirrors
    ``/drive``'s own tree flatten, kept separate so this router doesn't
    couple to Drive's richer per-folder child-count view)."""
    edges = store.list_folders()
    by_parent: dict[int | None, list[tuple[int, str]]] = {}
    for ref_id, title, parent_id in edges:
        by_parent.setdefault(parent_id, []).append((ref_id, title))

    out: list[dict[str, Any]] = []
    # Guards a corrupted/cyclic parent_id chain (a folder that is its own
    # ancestor) from recursing forever and stack-overflowing the whole
    # /drive page — mirrors the visited-set style of drive._breadcrumb's
    # parent walk.
    seen: set[int] = set()

    def walk(parent: int | None, depth: int) -> None:
        for ref_id, title in by_parent.get(parent, []):
            if ref_id in seen:
                log.warning(
                    "folder %s revisits an ancestor in its own parent chain; "
                    "skipping cyclic branch",
                    ref_id,
                )
                continue
            seen.add(ref_id)
            out.append({"id": ref_id, "label": ("— " * depth) + (title or "")})
            walk(ref_id, depth + 1)

    walk(None, 0)
    return out


async def tags_suggest(request: Request, q: str = "") -> JSONResponse:
    """Autocomplete backend for the tag-filter chips — substring tag
    matches as JSON ``[{label, tag}]`` (``tag`` is the filter string to
    submit). Empty/1-char queries return nothing. Served only at
    ``/drive/tags/suggest`` (``routes/drive.py`` mounts this function);
    the legacy ``/items/tags/suggest`` alias had no caller and is gone
    (gr664412)."""
    q = (q or "").strip()
    if len(q) < 2:
        return JSONResponse([])
    store = get_store(request)
    rows = await asyncio.to_thread(store.suggest_tags, q, limit=10)
    return JSONResponse(
        [
            {"label": tag_display_label(ns, val), "tag": tag_filter_string(ns, val)}
            for ns, val, _n in rows
        ]
    )


@router.get("")
@router.get("/")
async def index(request: Request) -> Response:
    """Redirect to ``/drive``, preserving every filter verbatim — the
    merged Drive surface (``drive_redirects.folded_redirect``).
    """
    return folded_redirect("/items", query=request.url.query)
