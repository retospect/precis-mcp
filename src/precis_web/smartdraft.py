"""Smartdraft — the fisheye rail's LLM-free relevance engine.

One primitive: a prioritized list rendered at fidelity ∝ priority, capped
by a budget. Priority is *eye-pressure* — how much a chunk wants
noticing relative to the current focus — computed with no LLM, from:

- **keyword overlap** (`chunks.keywords`, KeyBERT) — literal,
- **reading proximity** (distance in reading order) — structural,
- **status boost** — pin/lock/pending need pokes through regardless of
  topical relevance.

Embedding-free on purpose: loading every vector + a python cosine
blocked the page for seconds on a 10k-chunk draft. **Semantic** signal
comes from the HNSW index at query time (`semantic_ranks`), not a scan.

Focus is a chunk (current para) or a query (search = "focus = these
keywords"). Rank once; three panes read the same ranking at three
densities — left TOC (whole map, thin, quiet runs collapsed), middle (top
few, thick), right (urgency-sorted). Module is the pure engine +
view-model; `routes/smartdraft.py` serializes it to HTML — same ranking
an MCP `focus` verb would serialize to text.

**Sole** draft reader: every draft deep link 30x-redirects into
`/smartdraft` (see the `precis_web` package docstring); `routes/drafts.py`
remains only as the shared editing/export/figure/lifecycle backend.
Full-document mode (relevance off) is default, O(window) not O(N): ±
`_FULLDOC_WINDOW` chunks render verbatim, rest are inert `skel`
placeholders lazily hydrated on scroll. :func:`focus_index` accepts both
the universal ``dc<id>`` handle and the legacy base58 form.

Review status: per-chunk marks read the ``chunk_review`` watermark ledger
(migration 0086) via `routes/drafts.py::_review_status_by_chunk` — persona
namespace ``flow``/``cites``/``structure``/``adversarial``/``toc``
(`precis.quest.review_fanout`) plus ``human`` as fixed point. Fanout is
incremental (stale chunks only) at prio 2; a persona row writes back only
from a clean, non-resumed tick concluding ``verdict: done``
(`executors/claude_inproc.py`) — else a false approval hides an
unreviewed section behind a green ✓.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC
from typing import TYPE_CHECKING, Any

from precis.draft.separators import SEPARATOR_STYLES
from precis.quest.review_fanout import ALL_PERSONAS, DOC_PERSONAS
from precis.store._chunks_ops import _prepare_filtered_ann
from precis.store._draft_ops import content_sha
from precis.utils import handle_registry
from precis.utils.figure_source import RenderSpec, resolve_figure_source
from precis.utils.table_data import table_payload
from precis.utils.wordcount import PROSE_CHUNK_KINDS

if TYPE_CHECKING:
    from precis.store.store import Store

log = logging.getLogger(__name__)

# ── pressure weights (tune later; env-overridable is a follow-up) ────────
_W_KEYWORD = 1.0
_W_PROX = 0.6
#: A pin/lock/need adds this so a marked chunk always clears the keep bar.
_STATUS_BOOST = 10.0
#: Body chunks below this pressure collapse into a ``⋯ N ⋯`` run (headings and
#: status-boosted chunks never collapse — the outline + needs always show).
_KEEP_THRESHOLD = 0.18
#: Middle reading window around the focus (forward-biased, sized to fill a
#: typical viewport). A true measure-and-fill is a client-side follow-up.
_MID_BACK = 4
_MID_FWD = 6
#: Full-document (📄, relevance-off) mode renders ±this-many chunks around the
#: focus verbatim server-side; everything else is a lazily-hydrated `skel`
#: placeholder. Keeps the initial full-doc page O(window), not O(N), on a huge
#: draft — the client fills the rest on scroll (`/blocks`). Fisheye mode is
#: already bounded by `_TOC_BUDGET`; this bounds the one unbounded reading path.
_FULLDOC_WINDOW = 40
#: Verbatim cap for the ±1 neighbours (truncated toward the focus edge so the
#: text reads continuously into/out of the focus).
_NEIGHBOR_CAP = 400
#: How many high-pressure *non-neighbour* chunks to surface as "relevant
#: elsewhere" under the middle window.
_ELSEWHERE_K = 4
#: The fisheye's keep budget — the max number of *soft* keeps (keyword-shared /
#: above-threshold) rendered as TOC rows; the rest collapse into ``⋯ n ⋯`` runs.
#: Headings, status (pin/lock), and search hits are *hard* keeps and never count
#: against it. Without this, a large draft whose focus shares a common keyword
#: kept thousands of rows — defeating the fisheye and bloating the page to
#: megabytes. This makes the render O(budget), not O(N). (The module's stated
#: principle: "fidelity ∝ priority, capped by a budget" — this is the cap.)
_TOC_BUDGET = 160

#: RRF fusion constant (standard ~60) + per-signal weights. A tag is
#: human-curated attention, so it outweighs the machine literal signals.
_RRF_K = 60
_SEARCH_W: dict[str, float] = {"v": 1.0, "k": 1.0, "t": 2.0, "s": 1.0}
#: Only the top-N most-similar chunks count as a *semantic* match (below that,
#: cosine is baseline noise — including it would make everything a hit).
_SEM_TOPN = 20


def is_rail_only(ref: Any) -> bool:
    """Whether a draft's ``[fi<id>]`` / hub cites render in the Claims rail
    only (no inline ◆/◇ in the prose). Set by ``meta.cite_render == 'rail'``
    (the briefing cast stamps it); reading-cast drafts that predate the flag
    are recognised by ``meta.cast``."""
    meta = getattr(ref, "meta", None) or {}
    return meta.get("cite_render") == "rail" or meta.get("cast") == "reading"


@dataclass(slots=True)
class ChunkNode:
    """One draft chunk with everything the render needs, joined from
    reading-order (structure) + blocks (keywords/embedding) + views (summary)."""

    idx: int  # position in reading order
    dc: str  # universal handle (dc<id>)
    base58: str  # legacy anchor — the reader scrolls to #c-<base58>
    chunk_id: int
    depth: int
    chunk_kind: str
    text: str
    summary: str
    keywords: list[str]
    #: content_sha of ``text`` — the optimistic-concurrency token the inline
    #: editor passes to ``POST /drafts/{id}/text`` (a stale one 409s).
    sha: str = ""
    #: chunk tags (``chunk_tags.value``) — the ``T`` search signal.
    tags: list[str] = field(default_factory=list)
    pinned: bool = False
    locked: bool = False
    #: Recovered ``{header, rows, caption}`` for a ``chunk_kind='table'``
    #: chunk (:func:`precis.utils.table_data.table_payload`), else ``None``.
    #: Feeds the ``⊞ edit table`` grid editor (shared ``draft_editors.
    #: draft_table_editor`` — gripe 56746) in the focus pane.
    table: dict[str, Any] | None = None
    #: Medium-aware render spec for a ``chunk_kind='figure'`` chunk
    #: (:func:`precis.utils.figure_source.resolve_figure_source`),
    #: else ``None``. Feeds the shared ``draft_figures.
    #: figure_media`` macro (gripe 56668) in the focus pane.
    figure_render: RenderSpec | None = None
    #: ``meta.figure.origin`` (``original``/``own_graph``/``third_party``) —
    #: the clearance-badge chip. ``None`` for a non-figure chunk.
    figure_origin: str | None = None
    #: Whether the figure is cleared to ship (medium-aware — an asset-less
    #: figure reads uncleared, a drawn canvas cleared). ``None`` for a
    #: non-figure chunk.
    figure_cleared: bool | None = None
    #: ``meta.figure.permission`` — the third-party publisher paper-trail
    #: (publisher / permission_id / status / dates / …), else ``None``.
    figure_permission: dict[str, Any] | None = None
    #: Whether this figure carries a ``meta.figure.data_package`` snapshot
    #: (a ``precis quest figure`` mint — schema 1, source/columns/rows) it
    #: can be re-rendered from — gates the "↻ refresh" button. A cheap
    #: truthiness check kept consistent with (but not importing)
    #: :func:`precis.export._data_package.collect_entry`, the export
    #: appendix's single source of truth for the same question. ``False``
    #: for a non-figure chunk.
    figure_has_data_package: bool = False
    #: ``meta.short`` for a ``chunk_kind='term'`` leaf — the
    #: term's primary label (may itself be the long descriptive form, e.g.
    #: ``'stereolithography'``). ``None`` for a non-term chunk.
    term_short: str | None = None
    #: ``meta.abbrev`` (gripe 56690) — a dedicated acronym surface, distinct
    #: from ``term_short``/``surface_forms``. ``None`` for a non-term chunk
    #: or a term without one.
    term_abbrev: str | None = None
    #: ``meta.surface_forms`` — extra aliases the leaf also hover-resolves
    #: under. Empty for a non-term chunk.
    term_surface_forms: list[str] = field(default_factory=list)
    #: Grounding provenance for a ``chunk_kind='paragraph'`` node —
    #: ``"sourced"`` / ``"pending"`` / ``"unsourced"``
    #: (:func:`precis_web.routes.drafts.provenance_state`), the reader's
    #: per-paragraph colour marker. ``""`` for a non-prose node (heading /
    #: figure / table / term), which has no citation surface.
    provenance: str = ""
    #: The chunk's structural parent (``None`` at root) — carried so the
    #: reader can compute which ``ulist``/``olist`` containers enclose a
    #: node (the list rail, gr553310) by walking ancestors, without a
    #: second store read.
    parent_chunk_id: int | None = None
    #: Bullet/number marker for an ``item`` node — ``•`` or ``N.`` from
    #: :func:`precis_web.routes.drafts._list_markers` (ordered siblings,
    #: honouring a container's ``meta.start``). ``""`` for a non-item node.
    item_marker: str = ""
    #: Direct ``item``-child count for a ``ulist``/``olist`` container —
    #: shown in its rail head ("list — N items") so the container reads as
    #: structure, never as missing content. ``0`` otherwise.
    list_items: int = 0
    #: ``meta.style`` (the section-style skill slug), ``""`` when unset —
    #: lets the outline drop a silent separator (a scene break) from the ToC.
    style: str = ""

    @property
    def is_heading(self) -> bool:
        return self.chunk_kind == "heading"

    @property
    def is_table(self) -> bool:
        return self.chunk_kind == "table"

    @property
    def is_figure(self) -> bool:
        return self.chunk_kind == "figure"

    @property
    def is_term(self) -> bool:
        return self.chunk_kind == "term"

    @property
    def is_list_container(self) -> bool:
        """A ``ulist``/``olist`` container — rendered as the left rail
        backing its ``item`` children, never an empty card (gr553310)."""
        return self.chunk_kind in ("ulist", "olist")

    @property
    def is_item(self) -> bool:
        return self.chunk_kind == "item"

    @property
    def list_label(self) -> str:
        """The rail-head / TOC label for a list container — ``list — 6
        items`` / ``numbered list — 1 item`` / ``empty list``. ``""`` on a
        non-container node."""
        return _list_label(self.chunk_kind, self.list_items)

    @property
    def is_prose(self) -> bool:
        """Whether this chunk is one of ``PROSE_CHUNK_KINDS`` (paragraph/
        aside/callout/claim) — the review widget's gate for the
        ``flow``/``cites`` run-persona buttons (item 3): those two personas only
        ever mint on prose chunks (:func:`precis.quest.review_fanout.
        _personas_for_kind`), so offering them on a table/figure/term/equation
        block would silently no-op the click."""
        return self.chunk_kind in PROSE_CHUNK_KINDS

    @property
    def editable(self) -> bool:
        """Only free-text body chunks are inline-editable via the *generic*
        focus branch's plain-text editor (a heading is text too). A table gets
        its own grid editor (``is_table`` / ``table`` — gripe 56746) and a
        figure its own medium-aware image render + clearance badge
        (``is_figure`` / ``figure_render`` — gripe 56668), so both are routed
        to a dedicated branch before this gate is consulted and stay outside
        it. NB a figure IS caption-editable — its branch wraps the same
        ``draft_edit`` editor around the ``<figure>`` with ``editable`` passed
        literally (``block_keys=false``, so Enter/Backspace can't split or
        merge the chunk holding the image); this property is not that gate."""
        return self.chunk_kind in ("paragraph", "heading")

    @property
    def has_status(self) -> bool:
        return self.pinned or self.locked


def _list_label(kind: str, count: int) -> str:
    """One list container's terse label — ``list — N items`` /
    ``numbered list — N items`` / ``empty list`` (gr553310)."""
    if kind not in ("ulist", "olist"):
        return ""
    which = "numbered list" if kind == "olist" else "list"
    if not count:
        return f"empty {which}"
    return f"{which} — {count} item{'s' if count != 1 else ''}"


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / len(a | b) if inter else 0.0


def _first_line(text: str, cap: int = 140) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= cap else flat[: cap - 1].rstrip() + "…"


def _trunc_head(text: str, cap: int) -> str:
    """Keep the START (drop the end) — for the +1 neighbour, whose beginning
    flows out of the focus."""
    t = (text or "").strip()
    return t if len(t) <= cap else t[: cap - 1].rstrip() + "…"


def _trunc_tail(text: str, cap: int) -> str:
    """Keep the END (drop the beginning) — for the −1 neighbour, whose tail
    leads into the focus."""
    t = (text or "").strip()
    return t if len(t) <= cap else "…" + t[-(cap - 1) :].lstrip()


# ── base-node cache ──────────────────────────────────────────────────────
# Building the nodes is 4 serial DB round-trips (reading-order + blocks + views
# + tags) plus an O(N) construction — ~0.35s on a 9.8k-chunk draft, and it's
# *identical* across navigations within the same draft (only the focus, a query
# param, changes). So cache the base nodes (pins/locks NOT baked in — those are
# a cheap per-request overlay) keyed by ref_id, invalidated by a cheap content
# version (a digest over each live chunk's identity, position and content_sha)
# with a TTL backstop for out-of-band drift (worker re-summarize/keyword). This
# is what makes click-around instant: the first focus pays the build, the rest
# read the cache + re-run only the ~7ms assemble_view.
#: {ref_id: (monotonic_stamp, version_token, base_nodes)}
_NODE_CACHE: dict[int, tuple[float, str, list[ChunkNode]]] = {}
#: Guards :data:`_NODE_CACHE` — request handlers run on FastAPI's threadpool
#: (sync routes) or concurrently under async, so two requests can race a
#: read-check-write on the same ref's entry without this (a `dict` mutation
#: isn't atomic across the check-then-set in :func:`build_nodes`).
_NODE_CACHE_LOCK = threading.Lock()
#: Rebuild after this many seconds regardless of version — heals drift a worker
#: made without minting a new chunk_id (summary/keyword rewrites, tag edits from
#: outside the smartdraft write path, which calls :func:`invalidate` directly).
_NODE_TTL = 45.0


def _cache_version(store: Store, ref_id: int) -> str | None:
    """Cheap content token for a draft: ``digest:tags`` over its live chunks.

    Digest folds in every input :func:`_build_nodes_uncached` reads off
    the chunk row: ``chunk_id`` (add/retire), ``pos``/``parent_chunk_id``
    (move/re-parent), ``content_sha`` (text). Hashing content rather than
    counting rows is load-bearing: ``store.drafts.edit_text`` UPDATEs a
    chunk in place, so ``count(*) + max(chunk_id)`` wouldn't move on an
    edit. ``chunk_tags`` count covers tag add/remove.

    Self-invalidating for writes from any source (smartdraft route, MCP
    ``edit``/``tag`` verbs, a worker) — not just callers of
    :func:`invalidate`. Derived data a worker rewrites without touching
    the chunk row (summaries, keywords) is still the TTL's job.

    One round-trip. Returns ``None`` if the store can't answer (FakeStore
    in tests, pool-less handle) — caller then skips the cache, preserving
    pre-cache always-rebuild behaviour."""
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT "
                " (SELECT coalesce(md5(string_agg("
                "      chunk_id || ':' || coalesce(pos::text, '')"
                "      || ':' || coalesce(parent_chunk_id::text, '')"
                "      || ':' || coalesce(content_sha, ''), ',' ORDER BY chunk_id"
                "    )), '') FROM chunks WHERE ref_id = %s AND retired_at IS NULL), "
                " (SELECT count(*) FROM chunk_tags ct JOIN chunks c "
                "    ON c.chunk_id = ct.chunk_id WHERE c.ref_id = %s)",
                (ref_id, ref_id),
            ).fetchone()
    except Exception:
        return None
    return f"{row[0]}:{row[1]}" if row else None


def invalidate(ref_id: int) -> None:
    """Drop a draft's cached base nodes — call from any smartdraft write path
    (tag add/remove) so the change shows on the very next render, not after the
    TTL. Body-text edits self-invalidate via :func:`_cache_version`."""
    with _NODE_CACHE_LOCK:
        _NODE_CACHE.pop(ref_id, None)


def render_version(store: Store, ref_id: int, overlays: Iterable[Any] = ()) -> str:
    """The ``v`` token ``#sd-state`` ships to the reader's prefetch cache
    (gr553319). A cached ``?focus=`` page revalidates by asking "is the
    render the server would send now still mine?" — this digest answers it.

    The chunk digest (:func:`_cache_version` — any live chunk's
    id/pos/parent/content_sha, plus the tag count) covers block text and
    structure; ``overlays`` folds in the per-request state a render also
    shows but the digest can't see — the marks set (pins/eyes/locks ride
    per-request over the cached nodes), the review ledger, the authored-
    stamp index. ``""`` when the store can't version (the client treats
    every entry as untrusted and skips caching — the FakeStore path)."""
    ver = _cache_version(store, ref_id)
    if ver is None:
        return ""
    src = ver + "|" + json.dumps(list(overlays), sort_keys=True, default=str)
    return hashlib.sha256(src.encode("utf-8")).hexdigest()[:24]


def _apply_marks(nodes: list[ChunkNode], marks: dict[str, Any] | None) -> None:
    """Stamp pin/lock status onto (cached) nodes from ``marks`` — a cheap
    per-request overlay so marks needn't invalidate the cache. Sets *both* flags
    on *every* node each call (clearing a prior request's overlay), so a shared
    cached list stays consistent. Safe because the reader route runs the build →
    render span synchronously (no ``await`` yields inside it)."""
    pins = set((marks or {}).get("pens") or []) | set((marks or {}).get("eyes") or {})
    locked = set((marks or {}).get("locks") or [])
    for n in nodes:
        n.pinned = n.dc in pins
        n.locked = n.dc in locked


def build_nodes(
    store: Store, ref_id: int, *, marks: dict[str, Any] | None = None
) -> list[ChunkNode]:
    """Assemble the draft's chunks into `ChunkNode`s (cached per draft; see
    :data:`_NODE_CACHE`). ``marks`` stamps pin/lock status as a per-request
    overlay on top of the cached base."""
    ver = _cache_version(store, ref_id)
    now = time.monotonic()
    with _NODE_CACHE_LOCK:
        ent = _NODE_CACHE.get(ref_id)
    if ver is not None and ent and ent[1] == ver and now - ent[0] < _NODE_TTL:
        nodes = ent[2]
    else:
        nodes = _build_nodes_uncached(store, ref_id)
        if ver is not None:
            with _NODE_CACHE_LOCK:
                _NODE_CACHE[ref_id] = (now, ver, nodes)
    _apply_marks(nodes, marks)
    return nodes


def _build_nodes_uncached(store: Store, ref_id: int) -> list[ChunkNode]:
    """The actual build — one join over reading-order (structure) +
    `list_chunks_for_ref` (keywords) + `block_views` (llm summary) + chunk tags.
    Pins/locks are left False; :func:`_apply_marks` overlays them per request."""
    # Lazy import: `routes.drafts` imports FROM this module (top-level
    # `precis_web.smartdraft`) via `routes.smartdraft` — an eager module-level
    # import here would risk a load-order cycle. Cheap (no heavy work at
    # import time) and called once per (cache-missed) build.
    from precis_web.routes.drafts import _list_markers, provenance_state

    chunks = store.drafts.reading_order(ref_id)
    # NB: do NOT load embeddings here — for a 10k-chunk draft that fetches ~10M
    # floats and (with a python cosine) blocks the page for seconds. Semantic is
    # served by the HNSW index at query time (`semantic_ranks`), not a full scan.
    blocks = {b.id: b for b in store.chunks.list_chunks_for_ref(ref_id)}
    views = store.drafts.block_views(ref_id)
    tag_map = _load_chunk_tags(store, ref_id)
    # List structure (gr553310): per-``item`` bullet/number markers, and each
    # ``ulist``/``olist`` container's direct item count for its rail head.
    marker_map, _ordered = _list_markers(chunks)
    kind_by_id = {c.chunk_id: c.chunk_kind for c in chunks}
    item_counts: dict[int, int] = {}
    for c in chunks:
        pid = getattr(c, "parent_chunk_id", None)
        if (
            c.chunk_kind == "item"
            and pid is not None
            and kind_by_id.get(pid) in ("ulist", "olist")
        ):
            item_counts[pid] = item_counts.get(pid, 0) + 1
    nodes: list[ChunkNode] = []
    for i, c in enumerate(chunks):
        b = blocks.get(c.chunk_id)
        v = views.get(c.dc, {}) or {}
        kws = list(b.keywords) if (b and b.keywords) else _kw_from_view(v)
        summary = v.get("summary") or _first_line(c.text)
        if not summary and c.chunk_kind in ("ulist", "olist"):
            # A container's text is empty by design — label it by what it
            # holds, so a TOC/summary row never reads as blank.
            summary = _list_label(c.chunk_kind, item_counts.get(c.chunk_id, 0))
        is_table = c.chunk_kind == "table"
        table = table_payload(getattr(c, "meta", None), c.text) if is_table else None
        is_figure = c.chunk_kind == "figure"
        fig_meta = (
            (getattr(c, "meta", None) or {}).get("figure", {}) if is_figure else {}
        )
        fsrc = resolve_figure_source(store, c) if is_figure else None
        dp = fig_meta.get("data_package") if is_figure else None
        has_data_package = bool(
            isinstance(dp, dict)
            and dp.get("schema") == 1
            and "columns" in dp
            and "rows" in dp
        )
        is_term = c.chunk_kind == "term"
        term_meta = (getattr(c, "meta", None) or {}) if is_term else {}
        is_paragraph = c.chunk_kind == "paragraph"
        nodes.append(
            ChunkNode(
                idx=i,
                dc=c.dc,
                base58=c.base58 or "",
                chunk_id=c.chunk_id,
                depth=c.depth,
                chunk_kind=c.chunk_kind,
                text=c.text or "",
                summary=summary,
                keywords=kws,
                sha=content_sha(c.text or ""),
                tags=tag_map.get(c.chunk_id, []),
                table=table,
                figure_render=fsrc.render if fsrc else None,
                figure_origin=fig_meta.get("origin") if is_figure else None,
                figure_cleared=fsrc.cleared if fsrc else None,
                figure_permission=fig_meta.get("permission") if is_figure else None,
                figure_has_data_package=has_data_package,
                term_short=term_meta.get("short") if is_term else None,
                term_abbrev=term_meta.get("abbrev") if is_term else None,
                term_surface_forms=list(term_meta.get("surface_forms") or [])
                if is_term
                else [],
                provenance=provenance_state(c.text or "") if is_paragraph else "",
                parent_chunk_id=getattr(c, "parent_chunk_id", None),
                item_marker=marker_map.get(c.dc, ""),
                list_items=item_counts.get(c.chunk_id, 0),
                style=str((getattr(c, "meta", None) or {}).get("style") or ""),
            )
        )
    return nodes


def _kw_from_view(v: dict[str, str]) -> list[str]:
    raw = v.get("keywords") or ""
    return [k.strip() for k in raw.split(",") if k.strip()]


def _load_chunk_tags(store: Store, ref_id: int) -> dict[int, list[str]]:
    """``{chunk_id: [tag value, …]}`` for a ref's chunks (``chunk_tags`` — the
    ``T`` search signal). Best-effort: a store without a raw pool degrades to
    no tags rather than raising."""
    out: dict[int, list[str]] = {}
    try:
        with store.pool.connection() as conn:
            rows = conn.execute(
                "SELECT ct.chunk_id, t.value FROM chunk_tags ct "
                "JOIN tags t ON t.tag_id = ct.tag_id "
                "JOIN chunks c ON c.chunk_id = ct.chunk_id "
                "WHERE c.ref_id = %s",
                (ref_id,),
            ).fetchall()
    except Exception:
        return out
    for cid, val in rows:
        out.setdefault(int(cid), []).append(str(val))
    return out


def focus_index(nodes: list[ChunkNode], focus_dc: str | None) -> int:
    """The reading-order index of the focus chunk, defaulting to the first
    *prose* body chunk — skipping glossary ``term`` leaves, so a draft that
    opens with a big Glossary section lands the reader on its intro paragraph,
    not an abbreviation (else first body chunk, else 0). A missing/stale
    handle degrades to the same default.

    ``focus_dc`` may be the universal ``dc<id>`` handle OR the legacy base58
    anchor (``chunks.handle``, optionally ``¶``/``c-`` prefixed): the app-wide
    ``/c/<handle>`` and agentlog deep links carry base58, so accepting both
    lets every ``¶``/``§`` citation click land on the right chunk here."""
    if focus_dc:
        base = focus_dc.lstrip("¶")
        if base.startswith("c-"):
            base = base[2:]
        for n in nodes:
            if n.dc == focus_dc or n.base58 == base:
                return n.idx
    for n in nodes:
        if not n.is_heading and not n.is_term:
            return n.idx
    for n in nodes:
        if not n.is_heading:
            return n.idx
    return 0


def _term_surfaces(term: ChunkNode) -> list[str]:
    """The string surfaces a term chunk is known by — its ``short``, its
    dedicated ``abbrev`` (gripe 56690), and each ``surface_forms`` alias —
    longest first (mirrors :func:`precis_web.linkify._highlight_abbrevs`'s
    matching, so ``RNA-seq`` beats ``RNA``). Deliberately excludes ``text``:
    per :meth:`precis.store._draft_ops.PapersMixin.defined_terms`, a term
    leaf's ``text`` is its DEFINITION prose, never a lookup surface — a
    paragraph merely containing the definition wording is not an
    "occurrence" of the term any more than it would get a live
    ``<abbr class="pa">`` highlight in the reader. A glossary term has no
    ``mpn`` (that's the manufacturing-part surface), so it's omitted here."""
    surfaces = {
        s.strip()
        for s in (term.term_short, term.term_abbrev, *term.term_surface_forms)
        if s and s.strip()
    }
    return sorted(surfaces, key=len, reverse=True)


def term_occurrences(nodes: list[ChunkNode], term: ChunkNode) -> list[ChunkNode]:
    """Every *other* chunk in ``nodes`` (already-loaded — no DB scan) whose
    text mentions one of ``term``'s surfaces — the "occurs in N places"
    backlink list for a focused glossary/registry term (gripe 56690). Mirrors
    :func:`precis_web.linkify._highlight_abbrevs` EXACTLY — same surface set
    (excludes the definition ``text``, see :func:`_term_surfaces`), same
    longest-surface-first + word-boundary + plural/possessive inflection
    pattern, and the same case-SENSITIVE matching (no ``re.IGNORECASE``) —
    so this count equals the number of paragraphs that actually get a live
    highlight, not a superset that also catches definition-prose mentions or
    case variants the reader never highlights. A chunk matching more than
    one surface (e.g. both ``STL`` and ``stereolithography``) is counted
    once, not per surface. Reading-order-preserving."""
    surfaces = _term_surfaces(term)
    if not surfaces:
        return []
    pat = re.compile(
        r"(?<![\w-])(" + "|".join(re.escape(s) for s in surfaces) + r")"
        r"(?:s|es|'s|’s)?(?!\w)"
    )
    return [n for n in nodes if n.dc != term.dc and n.text and pat.search(n.text)]


def pressures(nodes: list[ChunkNode], focus_idx: int) -> dict[int, float]:
    """Eye-pressure of every chunk relative to the focus (§ module docstring).
    The focus itself is 1.0; everything else is the weighted signal sum + any
    status boost."""
    if not nodes:
        return {}
    f = nodes[focus_idx]
    fk = set(f.keywords)
    out: dict[int, float] = {}
    for n in nodes:
        if n.idx == focus_idx:
            out[n.idx] = 1.0
            continue
        kw = _jaccard(fk, set(n.keywords))
        prox = 1.0 / (1.0 + abs(n.idx - focus_idx))
        p = _W_KEYWORD * kw + _W_PROX * prox
        if n.has_status:
            p += _STATUS_BOOST
        out[n.idx] = p
    return out


# ── view model: the three panes over one ranking ─────────────────────────


@dataclass(slots=True)
class TocRow:
    """A left-pane row: either a kept chunk (relevant / heading / status) or a
    collapsed run of ≥2 quiet chunks (``collapsed_nodes`` carries them, so the
    marker can hover-list their summaries and click to open). A *single* quiet
    chunk is never collapsed — the ``⋯ 1 para ⋯`` marker saves no space."""

    node: ChunkNode | None = None
    pressure: float = 0.0
    #: True when this chunk shares ≥1 keyword with the focus — a first-class
    #: keep+highlight reason (distal shared-keyword paras surface in the map,
    #: not just spatial/embedding neighbours).
    shared: bool = False
    collapsed_nodes: list[ChunkNode] = field(default_factory=list)


@dataclass(slots=True)
class OutlineSection:
    """A node in the heading-outline tree — a heading plus the fisheye TOC rows
    that fall *directly* under it (kept body chunks + collapsed runs, before the
    first sub-heading) and its child sections. Rendered as a foldable
    ``<details>`` (CSS-only, no JS). ``open`` is the server-decided fold state:
    the focus's ancestor path (and any search-hit's path) ships open, the rest
    ship folded. ``heading=None`` is the synthetic root for any body that
    precedes the first heading."""

    heading: ChunkNode | None
    body: list[TocRow] = field(default_factory=list)
    children: list[OutlineSection] = field(default_factory=list)
    open: bool = False


def build_outline(
    toc_rows: list[TocRow], *, reveal_dcs: set[str] | None = None
) -> list[OutlineSection]:
    """Fold the flat fisheye TOC (headings + kept body + collapsed runs, in
    reading order) into a heading tree, nesting by ``depth``. Cheap — a single
    stack walk over the already-built rows, no DB. Sections on the path to any
    ``reveal_dcs`` (the focus + search hits) are opened; roots open by default
    when nothing is revealed. The heading tree is clean by construction (a
    heading's parent is always another heading — verified in prod), so depth is
    a faithful nesting key."""
    reveal_dcs = reveal_dcs or set()
    roots: list[OutlineSection] = []
    stack: list[OutlineSection] = []

    def open_path() -> None:
        for s in stack:
            s.open = True

    for row in toc_rows:
        n = row.node
        if n is not None and n.is_heading and n.style in SEPARATOR_STYLES:
            continue  # silent separator: no ToC entry, no section
        if n is not None and n.is_heading:
            sec = OutlineSection(heading=n)
            while stack and (
                stack[-1].heading is None or stack[-1].heading.depth >= n.depth
            ):
                stack.pop()
            (stack[-1].children if stack else roots).append(sec)
            stack.append(sec)
            if n.dc in reveal_dcs:
                open_path()
        else:
            if not stack:  # body before the first heading — synthetic root
                stack.append(OutlineSection(heading=None))
                roots.append(stack[-1])
            stack[-1].body.append(row)
            if n is not None and n.dc in reveal_dcs:
                open_path()

    if not reveal_dcs:  # no focus/hits to reveal → show the top level
        for r in roots:
            r.open = True
    return roots


def _est_px(n: ChunkNode) -> int:
    """A rough rendered-height estimate (px) for a full-doc ``skel`` spacer, so
    the un-hydrated document has a sane scroll height/scrollbar before its
    distant chunks are lazily filled. Deliberately approximate — the placeholder
    is replaced by the real block (its true height) the moment it nears the
    viewport; the estimate only has to keep the scrollbar from lurching wildly."""
    if n.is_heading:
        return 34
    if n.is_list_container:
        return 28  # a rail-head strip, no body
    if n.is_figure:
        return 240
    if n.is_table:
        return 180
    text = n.text or ""
    lines = (len(text) // 90) + text.count("\n") + 1
    return min(40 + lines * 22, 1200)


@dataclass(slots=True)
class MidRow:
    """A middle-pane row. ``mode`` grades the fidelity by distance to focus:
    ``full`` (focus) · ``tail``/``head`` (±1 verbatim, truncated toward the
    focus) · ``summary`` (±2). In full-document mode a distant chunk is a
    ``skel`` placeholder (``est`` px tall) the client hydrates lazily on scroll
    via ``/smartdraft/{ident}/blocks``. ``display`` is the text to render."""

    node: ChunkNode
    is_focus: bool
    mode: str = "summary"
    display: str = ""
    est: int = 0  # skel-mode height estimate (px) for the un-hydrated spacer
    #: List-rail structure (gr553310): how many ``<div class="sd-listrail">``
    #: wrappers to close / open before this row renders — a ``ulist``/``olist``
    #: container opens a rail backing its descendants instead of rendering as
    #: a standalone empty card.
    rail_close: int = 0
    rail_open: int = 0


@dataclass(slots=True)
class SmartView:
    ref_id: int
    focus: ChunkNode | None
    toc: list[TocRow] = field(default_factory=list)
    #: The heading-outline tree (foldable ``<details>`` in the reader) built from
    #: ``toc`` — the left pane's fisheye-mode backbone.
    outline: list[OutlineSection] = field(default_factory=list)
    middle: list[MidRow] = field(default_factory=list)
    elsewhere: list[ChunkNode] = field(default_factory=list)
    #: ``[dc, depth]`` per chunk in reading order — the keyboard nav sequence.
    #: Up/down step linearly; indent/outdent walk the depth (parent/child).
    order: list[list[Any]] = field(default_factory=list)
    #: All nodes (reading order) — the route searches these (`search_chunks`).
    nodes: list[ChunkNode] = field(default_factory=list)
    #: ``</div>`` count still owed after ``middle``'s last row — list rails
    #: left open by the final MidRow (gr553310).
    rail_tail: int = 0


def _left_toc(
    nodes: list[ChunkNode],
    pres: dict[int, float],
    *,
    relevance: bool,
    shared_idx: set[int] | None = None,
    keep_dcs: set[str] | None = None,
    budget: int | None = None,
) -> list[TocRow]:
    """The fisheye TOC. ``relevance=False`` → the plain full outline (every
    chunk). ``relevance=True`` → keep headings + status + **keyword-shared** +
    high-pressure chunks; collapse quiet-irrelevant runs to a ``⋯ n ⋯`` marker
    (order never reshuffles — only expand/collapse tracks the focus).
    ``keep_dcs`` (search hits) are always kept — the in-TOC search view shows
    every match, uncollapsed. ``budget`` caps the *soft* keeps (shared /
    above-threshold) to the top-N by pressure so the TOC is O(budget), not O(N),
    on a huge draft; headings / status / hits are hard keeps, uncapped."""
    shared_idx = shared_idx or set()
    keep_dcs = keep_dcs or set()
    # Under a budget, pre-select which soft keeps survive: the highest-pressure
    # `budget` of the shared/above-threshold candidates. The rest collapse.
    soft_ok: set[int] | None = None
    if relevance and budget is not None:
        cands = [
            n.idx
            for n in nodes
            if not n.is_heading
            and not n.has_status
            and n.dc not in keep_dcs
            and (n.idx in shared_idx or pres.get(n.idx, 0.0) >= _KEEP_THRESHOLD)
        ]
        cands.sort(key=lambda i: pres.get(i, 0.0), reverse=True)
        soft_ok = set(cands[:budget])
    rows: list[TocRow] = []
    run: list[ChunkNode] = []

    def flush() -> None:
        if not run:
            return
        if len(run) == 1:  # a lone quiet chunk — show it, collapsing saves nothing
            n = run[0]
            rows.append(TocRow(node=n, pressure=pres.get(n.idx, 0.0)))
        else:
            rows.append(TocRow(collapsed_nodes=list(run)))
        run.clear()

    for n in nodes:
        is_shared = n.idx in shared_idx
        if soft_ok is not None:
            soft = n.idx in soft_ok
        else:
            soft = is_shared or pres.get(n.idx, 0.0) >= _KEEP_THRESHOLD
        keep = not relevance or n.is_heading or n.has_status or n.dc in keep_dcs or soft
        if keep:
            flush()
            rows.append(TocRow(node=n, pressure=pres.get(n.idx, 0.0), shared=is_shared))
        else:
            run.append(n)
    flush()
    return rows


def build_view(
    store: Store,
    ref_id: int,
    *,
    focus_dc: str | None = None,
    relevance: bool = True,
    marks: dict[str, Any] | None = None,
    keep_dcs: set[str] | None = None,
) -> SmartView:
    """Build the nodes for a draft and assemble its view (the store-backed entry;
    the route uses :func:`build_nodes` + :func:`assemble_view` directly so it can
    search the same nodes)."""
    nodes = build_nodes(store, ref_id, marks=marks)
    return assemble_view(
        nodes, ref_id=ref_id, focus_dc=focus_dc, relevance=relevance, keep_dcs=keep_dcs
    )


def assemble_view(
    nodes: list[ChunkNode],
    *,
    ref_id: int = 0,
    focus_dc: str | None = None,
    relevance: bool = True,
    keep_dcs: set[str] | None = None,
) -> SmartView:
    """Assemble the three-pane view from pre-built nodes. ``keep_dcs`` (search
    hits) are always shown in the TOC. Pure — the same object an MCP `focus` verb
    would serialize to text."""
    if not nodes:
        return SmartView(ref_id=ref_id, focus=None)
    fi = focus_index(nodes, focus_dc)
    pres = pressures(nodes, fi)
    # Chunks that share ≥1 keyword with the focus (the focus itself excluded) —
    # a first-class keep+highlight so distal shared-keyword paras surface.
    focus_kw = set(nodes[fi].keywords)
    shared_idx = (
        {n.idx for n in nodes if n.idx != fi and focus_kw & set(n.keywords)}
        if focus_kw
        else set()
    )
    toc = _left_toc(
        nodes,
        pres,
        relevance=relevance,
        shared_idx=shared_idx,
        keep_dcs=keep_dcs,
        budget=_TOC_BUDGET,
    )
    # Fold the flat TOC into the foldable heading-outline tree. Reveal (open) the
    # focus's section path + any search hit's path so what matters is unfolded.
    reveal = {nodes[fi].dc} | (keep_dcs or set())
    outline = build_outline(toc, reveal_dcs=reveal)

    middle: list[MidRow] = []
    if not relevance:
        # Full / uncompressed document. Only a window around the focus renders
        # verbatim server-side; distant chunks are `skel` placeholders (sized by
        # `_est_px`) the client hydrates lazily on scroll (via `/blocks`), so a
        # 10k-chunk draft costs a screenful of real nodes at load, not 10k. The
        # focus stays framed. The Fisheye⇄Full toggle drives both panes.
        lo = max(0, fi - _FULLDOC_WINDOW)
        hi = min(len(nodes), fi + _FULLDOC_WINDOW + 1)
        for i, n in enumerate(nodes):
            if i == fi:
                middle.append(
                    MidRow(node=n, is_focus=True, mode="full", display=n.text)
                )
            elif lo <= i < hi:
                middle.append(
                    MidRow(node=n, is_focus=False, mode="doc", display=n.text)
                )
            else:
                middle.append(
                    MidRow(
                        node=n, is_focus=False, mode="skel", display="", est=_est_px(n)
                    )
                )
    else:
        lo = max(0, fi - _MID_BACK)
        hi = min(len(nodes), fi + _MID_FWD + 1)
        for i in range(lo, hi):
            n = nodes[i]
            dist = i - fi
            if dist == 0:
                mode, display = "full", n.text
            elif dist == -1:
                mode, display = "tail", _trunc_tail(n.text, _NEIGHBOR_CAP)
            elif dist == 1:
                mode, display = "head", _trunc_head(n.text, _NEIGHBOR_CAP)
            else:
                mode, display = "summary", n.summary
            middle.append(
                MidRow(node=n, is_focus=(dist == 0), mode=mode, display=display)
            )

    # List rails (gr553310): a ``ulist``/``olist`` container never renders its
    # own empty card — it opens a left-rail wrapper that backs its descendants,
    # so its item children read as a real list. Membership walks
    # ``parent_chunk_id`` ancestors (not depth), so a nested list nests its
    # rail inside the parent's, and an item still lands inside its rail when
    # the container sits outside the rendered window (the fisheye middle
    # slice, or a full-doc skel gap). Each row carries the number of rail
    # ``<div>``s to close/open before it renders; ``rail_tail`` closes what
    # stays open after the last.
    rail_tail = 0
    if middle:
        by_id = {n.chunk_id: n for n in nodes}
        rail_stack: list[int] = []
        for m in middle:
            n = m.node
            chain: list[int] = []
            seen = {n.chunk_id}
            pid = n.parent_chunk_id
            while pid is not None and pid not in seen:
                seen.add(pid)
                p = by_id.get(pid)
                if p is None:
                    break
                if p.is_list_container:
                    chain.append(p.chunk_id)
                pid = p.parent_chunk_id
            chain.reverse()
            while rail_stack and rail_stack != chain[: len(rail_stack)]:
                rail_stack.pop()
                m.rail_close += 1
            m.rail_open = len(chain) - len(rail_stack)
            rail_stack = chain
            if n.is_list_container:
                m.rail_open += 1
                rail_stack = [*chain, n.chunk_id]
        rail_tail = len(rail_stack)

    # "relevant elsewhere" — highest-pressure chunks outside the fisheye window
    # (empty in full-doc mode, where everything is already shown). Kept on the
    # model for a future TOC-hover surfacing.
    elsewhere: list[ChunkNode] = []
    if relevance:
        near = {m.node.idx for m in middle}
        ranked = sorted(
            (n for n in nodes if n.idx not in near and not n.is_heading),
            key=lambda n: pres.get(n.idx, 0.0),
            reverse=True,
        )
        elsewhere = [
            n for n in ranked[:_ELSEWHERE_K] if pres.get(n.idx, 0.0) >= _KEEP_THRESHOLD
        ]

    return SmartView(
        ref_id=ref_id,
        focus=nodes[fi],
        toc=toc,
        outline=outline,
        middle=middle,
        elsewhere=elsewhere,
        order=[[n.dc, n.depth] for n in nodes],
        nodes=nodes,
        rail_tail=rail_tail,
    )


# ── search: multi-signal RRF fusion (V / K / T / semantic) ───────────────


@dataclass(slots=True)
class SearchHit:
    """One search result. ``v``/``k``/``t`` are the literal/keyword/tag matches
    (shown as badges *regardless* of whether the signal is active — an off
    signal renders greyed). ``s_rank`` is the semantic rank (1-based) when the
    chunk is in the top-N most-similar, else ``None``. ``score`` counts only the
    **active** signals (RRF)."""

    node: ChunkNode
    v: bool
    k: bool
    t: bool
    s_rank: int | None
    score: float


def search_chunks(
    nodes: list[ChunkNode],
    query: str,
    *,
    active: set[str],
    semantic_ranks: dict[int, int] | None = None,
    weights: dict[str, float] | None = None,
) -> list[SearchHit]:
    """Fuse the four signals by **Reciprocal Rank Fusion** (the same fusion the
    corpus search uses): each active signal contributes ``w / (k + rank)``.
    Literal/keyword/tag are boolean (rank 1 when matched); semantic contributes
    by ``semantic_ranks`` (``{chunk_id: rank}`` from the HNSW top-N, computed once
    in SQL — never a python scan over every vector) — so a semantic-only hit still
    surfaces and a strong-semantic tie-breaks. A chunk with no *active* match
    scores 0 and is dropped. Results are sorted by score desc."""
    q = (query or "").strip().lower()
    if not q:
        return []
    w = weights or _SEARCH_W
    sranks = semantic_ranks or {}

    hits: list[SearchHit] = []
    for n in nodes:
        v = q in (n.text or "").lower()
        km = any(q in kw.lower() for kw in n.keywords)
        tm = any(q in tag.lower() for tag in n.tags)
        sr = sranks.get(n.chunk_id)
        score = 0.0
        if v and "v" in active:
            score += w["v"] / (_RRF_K + 1)
        if km and "k" in active:
            score += w["k"] / (_RRF_K + 1)
        if tm and "t" in active:
            score += w["t"] / (_RRF_K + 1)
        if sr is not None and "s" in active:
            score += w["s"] / (_RRF_K + sr)
        if score > 0:
            hits.append(SearchHit(node=n, v=v, k=km, t=tm, s_rank=sr, score=score))
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits


def semantic_ranks(
    store: Store, ref_id: int, query_vec: list[float] | None, *, k: int = _SEM_TOPN
) -> dict[int, int]:
    """``{chunk_id: rank}`` for a query's top-``k`` semantically-nearest chunks in
    a ref — computed by the **HNSW index** (pgvector ``<=>``), not a python scan
    over every vector. Empty on no query vector / any failure (semantic degrades
    to lexical, never 500s)."""
    if not query_vec:
        return {}
    lit = "[" + ",".join(repr(float(x)) for x in query_vec) + "]"
    try:
        with store.pool.connection() as conn:
            _prepare_filtered_ann(conn, k)
            rows = conn.execute(
                "SELECT c.chunk_id FROM chunks c "
                "JOIN chunk_embeddings ce ON ce.chunk_id = c.chunk_id "
                "WHERE c.ref_id = %s AND c.ord >= 0 "
                "ORDER BY ce.vector <=> %s::vector LIMIT %s",
                (ref_id, lit, k),
            ).fetchall()
    except Exception:
        return {}
    return {int(cid): rank for rank, (cid,) in enumerate(rows, start=1)}


# ── review status ───────────────────────────────────────────────────────────
# The per-block indicator, its dropdown, and the toolbar
# rollup all derive from ONE whole-draft ledger fetch
# (``routes/drafts.py::_review_status_by_chunk``, itself one
# ``Store.review_status_for_draft`` query) — everything below turns that
# chunk_id-keyed map into the per-node render payload the template needs,
# plus the read-time (never sha-pinned) citation-integrity flag (item 5c).
# Human sign-off supersedes machine state by design (proposal's "churn/
# termination model" decision): a chunk approved by ``human`` at its
# current sha is DONE regardless of what the machine personas say.

#: The per-chunk machine personas that gate a PROSE block's own state.
_MACHINE_PERSONAS: tuple[str, ...] = ("flow", "cites")
#: The per-chunk machine personas that gate a HEADING's own state, and a
#: prose block's *section* state (via its nearest heading ancestor).
_SECTION_PERSONAS: tuple[str, ...] = ("structure", "adversarial")
#: The four checker-strip letters (F C S A, gr553412) — ``human`` and
#: ``toc`` matrix rows never get a badge.
_BADGE_PERSONAS: tuple[str, ...] = _MACHINE_PERSONAS + _SECTION_PERSONAS
#: Personas a badge click confirms before posting — the expensive
#: opus-tier rung (``review_fanout._PERSONA_TIER``).
_OPUS_PERSONAS: frozenset[str] = frozenset({"structure", "adversarial", "toc"})
#: Checker name → the review's full name (the badge hover leads with it —
#: "F" alone means nothing to a reader).
_CHECKER_FULL: dict[str, str] = {
    "flow": "Flow",
    "cites": "Cites",
    "structure": "Structure",
    "adversarial": "Adversarial",
    "toc": "TOC",
    "human": "Human sign-off",
}
#: Badge states (gr553412) — icon per status: green ✓ passed, red ✗ the
#: recorded verdict asked for rework, amber ◷ the churn measure says the
#: text moved a lot since the run (``stale`` field, REVIEW_STALE_THRESHOLD),
#: grey ○ never run.
_BADGE_ICON: dict[str, str] = {
    "passed": "✓",
    "needs-work": "✗",
    "stale": "◷",
    "never": "○",
}
#: The same four states as hover/aria words.
_BADGE_WORD: dict[str, str] = {
    "passed": "passed",
    "needs-work": "needs work",
    "stale": "stale",
    "never": "never run",
}

#: Plain-language headline per :func:`review_indicator` ``state``, prefixed
#: to the tooltip ahead of the per-checker matrix (gr348557): a reader who
#: doesn't know the persona vocabulary (``flow``/``cites``/``structure``/…)
#: still gets a one-line answer to "what does this dot mean" before the
#: jargon. Grey/``empty`` is the state every block starts in right after
#: creation — the one the dogfood screenshot caught with no explanation at
#: all.
_STATE_HEADLINE: dict[str, str] = {
    "empty": "review pending — no check has run on this block yet",
    "machine": "machine-reviewed — awaiting human sign-off",
    "human": "human-reviewed — approved at the current text",
    "dirty": "edited since human approval — re-review needed",
}


def _age_str(at: Any) -> str:
    """A terse ``"2h ago"``/``"3d ago"`` for the tooltip — ``""`` when
    ``at`` is absent or unparseable (a synthetic never-reviewed row, or a
    test fixture that doesn't bother with a real timestamp)."""
    if not at:
        return ""
    try:
        from datetime import datetime

        ts = datetime.fromisoformat(at) if isinstance(at, str) else at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        secs = (datetime.now(UTC) - ts).total_seconds()
    except Exception:
        return ""
    if secs < 3600:
        return f"{max(1, int(secs // 60))}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def _run_at_str(at: Any) -> str:
    """``"last run 2026-11-02 14:10Z"`` — the badge hover's absolute
    timestamp (UTC, Z-labelled per the time convention); ``""`` when ``at``
    is absent or unparseable (same tolerance as :func:`_age_str`)."""
    if not at:
        return ""
    try:
        from datetime import datetime

        ts = datetime.fromisoformat(at) if isinstance(at, str) else at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        return f"last run {ts.astimezone(UTC):%Y-%m-%d %H:%MZ}"
    except Exception:
        return ""


def _verdict_needs_work(verdict: Any) -> bool:
    """``True`` when a recorded verdict is a rework ask — the ledger's
    free-text verdict is "led by 'approved' or 'needs-rework'" (the 0185
    mirror folds anything not ``approved%`` to ``rejected``), so every
    non-approval-led word counts: needs-rework, a bare ``rejected``, or a
    future non-approval verdict."""
    return bool(verdict) and not str(verdict).lower().startswith("approved")


def _badge_status(entry: dict[str, Any] | None) -> str:
    """One badge's state (gr553412): ``never`` with no ledger row;
    ``needs-work`` on a rework verdict (checked first — an explicit
    reviewer ask outranks inferred churn); ``stale`` on the churn measure
    (the record's own ``stale`` field — paragraph-churn for a prose
    persona, whole-section churn for a heading one — never plain
    ``dirty``, a one-word edit must not read as a rewrite); else
    ``passed`` (approved — a dirty-but-minor edit keeps the tick, the
    hover notes the drift)."""
    if entry is None:
        return "never"
    if _verdict_needs_work(entry.get("verdict")):
        return "needs-work"
    if entry.get("stale"):
        return "stale"
    return "passed"


def _matrix_row(
    checker: str, entry: dict[str, Any] | None, *, via_section: bool
) -> dict[str, Any]:
    """One tooltip-matrix line + badge row — ``✓ passed`` / ``✗ needs
    work`` / ``◷ stale`` / ``○ never run``, with the checker's verdict +
    age once it has ever run; section personas (item 2's "via section"
    imprecision) get an explicit suffix so the tooltip never reads as if
    the paragraph itself carries that persona."""
    status = _badge_status(entry)
    label = checker + (" (via section)" if via_section else "")
    bits = [f"{_BADGE_ICON[status]} {label} — {_BADGE_WORD[status]}"]
    if entry is not None:
        if entry.get("verdict"):
            bits.append(str(entry["verdict"]))
        age = _age_str(entry.get("at"))
        if age:
            bits.append(age)
    return {
        "checker": checker,
        "via_section": via_section,
        "status": status,
        "verdict": entry.get("verdict") if entry else None,
        "at": entry.get("at") if entry else None,
        "dirty": bool(entry.get("dirty")) if entry else False,
        "line": " · ".join(bits),
    }


def _scope_title(text: Any, cap: int = 80) -> str:
    """A heading's title for the badge scope phrase — whitespace-collapsed
    and capped so a long heading doesn't flood the hover."""
    t = " ".join(str(text or "").split())
    return t if len(t) <= cap else t[: cap - 1].rstrip() + "…"


def _badge_for(
    row: dict[str, Any], *, run_dc: str | None, scope: str
) -> dict[str, Any]:
    """One checker-strip badge (gr553412): the state icon, the instructive
    hover (the review's full name, its state, the scope a click covers,
    the action), and the click's POST scope (``run_dc`` — ``None`` when
    the persona has nothing to run on, e.g. a section-persona badge on a
    paragraph with no enclosing heading). ``confirm`` marks the opus-tier
    personas the click asks about first (the expensive rung)."""
    checker = row["checker"]
    name = _CHECKER_FULL.get(checker, checker.title())
    status = row["status"]
    if status == "never":
        state = "never run"
    elif status == "needs-work":
        # The verdict IS the reviewer note — led by 'needs-rework' per the
        # ledger's free-text convention, so strip that lead to keep the
        # hover's own "needs rework:" from doubling up.
        note = re.sub(
            r"^needs[\s_-]*rework[:\s-]*", "", str(row["verdict"]), flags=re.I
        )
        state = f"needs rework: {note}" if note else "needs rework"
    elif status == "stale":
        ran = _run_at_str(row.get("at"))
        state = f"stale — text changed a lot since{(', ' + ran) if ran else ''}"
    else:
        ran = _run_at_str(row.get("at"))
        state = f"{ran}, approved" if ran else "approved"
        if row.get("dirty"):
            state += " — text edited since"
    opus = checker in _OPUS_PERSONAS
    if run_dc:
        action = "click to run now" + (" (opus-tier — asks to confirm)" if opus else "")
    else:
        action = "nothing to run here"
    return {
        "icon": _BADGE_ICON[status],
        "title": f"{name} — {state}\n{scope} — {action}",
        "aria": f"{name}{' (via section)' if row['via_section'] else ''}: "
        f"{_BADGE_WORD[status]}",
        "run_dc": run_dc,
        "confirm": opus,
    }


def review_indicator(
    chunk_id: int,
    chunk_kind: str,
    status_by_chunk: dict[int, dict[str, Any]],
    *,
    section_titles: dict[int, str] | None = None,
) -> dict[str, Any] | None:
    """Derive one block's 4-state review indicator from the whole-draft
    ledger map (item 6). ``None`` when the chunk is absent from the map
    (not reviewable — no ``content_sha`` / retired / unordered, see
    ``_review_status_by_chunk``'s docstring).

    ``state`` is one of:

    * ``"empty"`` — checks outstanding (grey).
    * ``"machine"`` — every relevant machine persona approved at the current
      sha, human still pending (hollow/blue). A PROSE block's relevant
      personas are its own ``flow``/``cites`` PLUS its enclosing heading's
      ``structure``/``adversarial`` ("via section" — the nearest heading
      ancestor, ``_section_chunk_id``); a HEADING's are its own
      ``structure``/``adversarial`` (plus ``toc`` when the ledger map
      carries a ``toc`` row here — only the document's first chunk ever
      does).
    * ``"human"`` — ``human`` approved at the current sha (green).
    * ``"dirty"`` — was human-approved, edited since (amber).

    ``matrix`` is the tooltip's per-checker list (:func:`_matrix_row`), in
    persona → human display order; each of the four badge personas also
    carries a ``badge`` (:func:`_badge_for`) — icon, hover and the click's
    POST scope. ``section_titles`` maps ``chunk_id → heading text`` so a
    section-persona badge can name its scope ("this section: <heading>")
    — a missing id falls back to a bare "this section"."""
    own = status_by_chunk.get(chunk_id)
    if own is None:
        return None
    is_heading = chunk_kind == "heading"
    matrix: list[dict[str, Any]] = []
    machine_seen = False
    machine_ok = True

    def _gate(entry: dict[str, Any] | None) -> None:
        nonlocal machine_seen, machine_ok
        if entry is None or entry.get("dirty"):
            machine_ok = False
        else:
            machine_seen = True

    section_id = own.get("_section_chunk_id")
    if is_heading:
        for persona in _SECTION_PERSONAS:
            entry = own.get(persona)
            matrix.append(_matrix_row(persona, entry, via_section=False))
            _gate(entry)
    else:
        for persona in _MACHINE_PERSONAS:
            entry = own.get(persona)
            matrix.append(_matrix_row(persona, entry, via_section=False))
            _gate(entry)
        section = status_by_chunk.get(section_id) if section_id is not None else None
        for persona in _SECTION_PERSONAS:
            entry = section.get(persona) if section is not None else None
            matrix.append(_matrix_row(persona, entry, via_section=True))
            _gate(entry)
    if "toc" in own:  # rides on whichever chunk is document-first (item 10)
        entry = own.get("toc")
        matrix.append(_matrix_row("toc", entry, via_section=False))
        _gate(entry)

    human = own.get("human")
    matrix.append(_matrix_row("human", human, via_section=False))

    if human is not None and not human.get("dirty"):
        state = "human"
    elif human is not None and human.get("dirty"):
        state = "dirty"
    elif machine_seen and machine_ok:
        state = "machine"
    else:
        state = "empty"

    # Badge scopes (gr553412): flow/cites run on the block itself ("this
    # paragraph"); structure/adversarial run on the section — the heading's
    # own subtree on a heading block, the enclosing heading on a prose one
    # (a paragraph's badge mints nothing on the paragraph itself —
    # ``review_fanout._personas_for_kind`` gates them to headings, so
    # scoping the click to the paragraph would silently no-op). A prose
    # block with no enclosing heading gets no runnable badge at all.
    titles = section_titles or {}
    own_dc = handle_registry.format_handle("draft", chunk_id, chunk=True)
    scope_id: int | None
    run_dc: str | None
    for row in matrix:
        checker = row["checker"]
        if checker not in _BADGE_PERSONAS:
            continue
        if checker in _SECTION_PERSONAS:
            if is_heading:
                scope_id, run_dc = chunk_id, own_dc
            else:
                scope_id = section_id
                run_dc = (
                    handle_registry.format_handle("draft", int(section_id), chunk=True)
                    if section_id is not None
                    else None
                )
            title = _scope_title(titles.get(scope_id)) if scope_id is not None else ""
            scope = f"this section: {title}" if title else "this section"
            if run_dc is None:
                scope = "no enclosing section"
        else:
            scope, run_dc = "this paragraph", own_dc
        row["badge"] = _badge_for(row, run_dc=run_dc, scope=scope)

    headline = _STATE_HEADLINE[state]
    return {
        "state": state,
        "human": human,
        "matrix": matrix,
        "tooltip": headline + "\n" + "\n".join(r["line"] for r in matrix),
    }


def cite_integrity_ok(store: Store, text: str, cache: dict[int, bool]) -> bool:
    """``True`` unless ``text`` carries a cite token that fails to resolve
    (a dead/merged-away ``[pc<id>]``) or whose cited paper isn't held (a
    stub with zero body blocks — the same "to-fetch" signal
    ``handlers/_citations_view.py`` partitions on) — item 5c. Also covers a
    computational-evidence handle (:data:`precis.utils.mentions.
    COMPUTED_EVIDENCE_KINDS`, e.g. ``[st12]``): its cited ref must simply
    exist (right kind, not deleted) — these kinds have no fetch/body-block
    lifecycle, so the "held" (``count_chunks > 0``) check doesn't apply to
    them. Deliberately read-time, NOT sha-pinned: a paper can vanish from
    the corpus without the paragraph's own text changing, so a ledger
    checker would rot silently — this is recomputed on every render
    instead, never stored. Reuses ``_citations_view``'s token scanner
    rather than re-parsing the cite grammar; ``cache`` (shared across one
    render's blocks) avoids a repeat store hit for a ref cited from several
    paragraphs — ref_ids are one global sequence across kinds, so a
    computational-evidence entry can't collide with a paper entry."""
    from precis.handlers._citations_view import _iter_chunk_tokens
    from precis.utils import handle_registry
    from precis.utils.mentions import COMPUTED_EVIDENCE_KINDS

    for _raw, tag, payload in _iter_chunk_tokens(text or ""):
        if tag != "handle":
            continue  # a pub_id placeholder either resolves or is
            # accidental base32-looking prose (_citations_view's own
            # phrase) — neither is an integrity problem this flag raises.
        parsed = handle_registry.parse(payload)
        if parsed is None:
            continue  # a well-formed handle of some other kind — not a cite
        kind, is_chunk, pk = parsed
        if kind in COMPUTED_EVIDENCE_KINDS:
            if is_chunk:
                resolved = store.resolve_handle(payload)
                if resolved is None or resolved.kind != kind:
                    return False  # dead/merged-away chunk cite
                ref_id = resolved.ref_id
            else:
                ref_id = pk
            exists = cache.get(ref_id)
            if exists is None:
                exists = store.get_ref(kind=kind, id=ref_id) is not None
                cache[ref_id] = exists
            if not exists:
                return False  # cited computational ref doesn't exist
            continue
        if kind != "paper":
            continue
        if is_chunk:
            resolved = store.resolve_handle(payload)
            if resolved is None or resolved.kind != "paper":
                return False  # dead/merged-away chunk cite
            ref_id = resolved.ref_id
        else:
            ref_id = pk
        held = cache.get(ref_id)
        if held is None:
            held = store.chunks.count_chunks(ref_id) > 0
            cache[ref_id] = held
        if not held:
            return False  # cited paper isn't held (a stub)
    return True


def _finding_cite(m: re.Match[str]) -> tuple[str, str | None] | None:
    """``(finding handle, pin)`` when the ``_COMBINED_BODY`` match ``m``
    cites a finding record (``[fi5]``, ``[label](fi5)``, ``fi5``), else
    ``None``."""
    finding = (
        (m.group("tgt") or "").strip()
        if m.group("disp")
        else (m.group("bare") or m.group("bcite") or "")
    )
    parsed = handle_registry.parse(finding)
    if parsed is None or parsed[0] != "finding" or parsed[1]:
        return None
    return finding, m.groupdict().get("pin")


def _prewarm_finding_retractions(
    store: Any, texts: list[str], cache: dict[Any, Any]
) -> None:
    """Resolve every unpinned finding cite in ``texts`` into
    :func:`retraction_targets`' cache in bulk: the cited hubs' evidence,
    cite keys and evidence papers in a fixed number of queries instead of
    ~a dozen round trips per hub. Fills only entries whose answer equals
    the lazy per-cite path's: a live finding whose keys resolve directly,
    and a non-SI live paper per key. A pinned cite, a merged or missing
    finding, a hub that falls back to its conjuncts and an SI evidence
    record stay with the lazy path."""
    from precis.export.latex import _COMBINED_BODY, _iter_refs
    from precis.store.si_links import SI_PDF_ROLE
    from precis.taproot.cite import bibliographic_targets, hub_cite_keys
    from precis.taproot.seniority import derive_evidence_bulk, is_claim_hub_bulk
    from precis.utils import mentions

    wanted: dict[tuple[str, str, str | None], int] = {}
    for text in texts:
        for m in _iter_refs(text or "", _COMBINED_BODY):
            hit = _finding_cite(m)
            if hit is None or mentions.parse_pin_suffix(hit[1])[0] is not None:
                continue
            cache_key = ("finding", hit[0], hit[1])
            parsed = handle_registry.parse(hit[0])
            if cache_key not in cache and parsed is not None:
                wanted[cache_key] = int(parsed[2])
    if not wanted:
        return
    findings = {
        rid: ref
        for rid, ref in store.fetch_refs_by_ids(
            set(wanted.values()), include_deleted=False
        ).items()
        if ref.kind == "finding"
    }
    if not findings:
        return
    hub_flags = is_claim_hub_bulk(store, findings)
    evidence = derive_evidence_bulk(store, [r for r in findings if hub_flags.get(r)])
    supporter_ids = {
        e.paper_ref_id
        for ev in evidence.values()
        for e in ev.originators + ev.corroborators
    }
    cite_key_map: dict[int, list[str]] = {}
    paper_refs: dict[int, Any] = {}
    remap: dict[int, int] = {}
    if supporter_ids:
        cite_key_map = store.ref_cite_keys_bulk(supporter_ids)
        paper_refs = store.fetch_refs_by_ids(supporter_ids, include_deleted=False)
        remap = bibliographic_targets(store, sorted(supporter_ids))
    keys_by_finding: dict[int, list[str]] = {}
    for rid, ref in findings.items():
        if rid in evidence:
            keys, _notes = hub_cite_keys(
                store,
                evidence[rid],
                cite_key_map=cite_key_map,
                paper_refs=paper_refs,
                remap=remap,
            )
        else:
            meta = ref.meta or {}
            key = meta.get("primary_cite_key") or meta.get("pub_id")
            keys = [str(key)] if key else []
        if keys:
            keys_by_finding[rid] = keys
    for cache_key, rid in wanted.items():
        if rid in keys_by_finding:
            cache[cache_key] = keys_by_finding[rid]
    si_cache = cache.setdefault("si_slug", {})
    for pid, aliases in cite_key_map.items():
        ref = paper_refs.get(pid)
        if ref is None or ref.kind != "paper" or not ref.slug:
            continue
        if ref.pdf_role == SI_PDF_ROLE:
            continue
        for alias in aliases:
            si_cache.setdefault(alias, (str(ref.slug), False))
        cache.setdefault(("r", str(ref.slug)), ref)


def retraction_targets(
    store: Any, text: str, cache: dict[Any, Any]
) -> list[tuple[str, Any]]:
    """Resolve the papers cited in the block using the export grammar.

    Reads the LaTeX exporter's citation grammar (``_COMBINED_BODY`` via
    ``_iter_refs``, which skips bare ``pa<id>`` tokens inside verbatim
    spans: code, not a cite, td607394). A ``[fi]`` claim-hub or finding
    cite is mined through its evidence papers (``finding_retraction_keys``),
    so a retraction on a paper the finding rests on shows at the finding.

    The cache is shared across the rendered window so repeated handles and
    cite keys resolve once. Finding citations use the same derived and pinned
    evidence as the LaTeX renderer.
    """
    if not text:
        return []
    from precis.export import walker
    from precis.export.latex import (
        _COMBINED_BODY,
        _RAWCITE_HANDLE,
        _iter_refs,
        finding_retraction_keys,
    )
    from precis.export.sources import _resolve_source_ref
    from precis.utils import mentions

    si_cache = cache.setdefault("si_slug", {})
    si_target = cache.setdefault("si_target", {})

    def _handle_key(token: str) -> str | None:
        """A paper/patent handle token → its cite key, once per window."""
        k = ("h", token)
        if k not in cache:
            hit = walker.resolve_cite_handle(store, token)
            cache[k] = hit[0] if hit else None
        return cache[k]

    def _slug_key(slug: str) -> str:
        """A written cite slug → its canonical cite key (alias → slug, SI
        record → parent) — memoised inside ``si_cache``/``si_target``."""
        key, _is_si = walker.resolve_si_slug(
            slug,
            store,
            si_cache=si_cache,
            target_cache=si_target,
            warnings=[],
        )
        return key

    def _ref_for(key: str) -> Any | None:
        """A cite key → its paper/patent/datasheet ref, once per window."""
        k = ("r", key)
        if k not in cache:
            cache[k] = _resolve_source_ref(store, key)
        return cache[k]

    targets: list[tuple[str, Any]] = []
    for m in _iter_refs(text, _COMBINED_BODY):
        label: str | None = None
        key: str | None = None
        if m.group("rawcite") is not None:
            hm = _RAWCITE_HANDLE.match(m.group("rawcite"))
            if hm is not None:
                label = hm.group(0)
                key = _handle_key(label)
        elif m.group("disp") is not None:
            tgt = m.group("tgt").strip()
            if tgt.startswith("§"):
                cm = mentions.DRAFT_CITE_PATTERN.fullmatch(tgt)
                if cm is not None:
                    label = cm.group("slug")
                    key = _slug_key(label)
            else:
                base, _sel = handle_registry.split_selector(tgt)
                parsed = handle_registry.parse(base)
                if parsed is not None and parsed[0] in ("paper", "patent"):
                    label = base
                    key = _handle_key(tgt)
        elif m.group("bare") is not None:
            bare = m.group("bare")
            if bare[0] == "§":
                cm = mentions.DRAFT_CITE_PATTERN.fullmatch(
                    bare + (m.group("sel") or "")
                )
                if cm is not None:
                    label = cm.group("slug")
                    key = _slug_key(label)
            elif bare[0] != "¶":
                tgt = bare + (m.group("sel") or "")
                parsed = handle_registry.parse(bare)
                if parsed is not None and parsed[0] in ("paper", "patent"):
                    label = bare
                    key = _handle_key(tgt)
        elif m.group("ref") is not None:
            if m.group("kind") == "paper":
                label = m.group("id")
                key = _slug_key(label)
        elif m.group("bare_paper") is not None:
            label = m.group("bare_paper").split("~", 1)[0]
            key = _slug_key(label)
        elif m.group("bcite") is not None:
            token = m.group("bcite")
            parsed = handle_registry.parse(token)
            if parsed is not None and parsed[0] in ("paper", "patent"):
                label = token
                key = _handle_key(token)
        if key is None or label is None:
            hit = _finding_cite(m)
            if hit is not None:
                finding, pin = hit
                cache_key = ("finding", finding, pin)
                if cache_key not in cache:
                    cache[cache_key] = (
                        finding_retraction_keys(store, finding, pin)
                        if store.resolve_handle(finding) is not None
                        else []
                    )
                for finding_key in cache[cache_key]:
                    ref = _ref_for(_slug_key(finding_key))
                    if ref is not None:
                        targets.append((finding, ref))
            continue
        ref = _ref_for(key)
        if ref is not None:
            targets.append((label, ref))

    return targets


def retraction_issues_in(
    store: Any, text: str, cache: dict[Any, Any], *, dc: str = ""
) -> list[dict[str, str]]:
    """Issues for the papers this block cites, one per distinct message.

    ``retracted-citation``: some notice on a cited paper is open for this
    block revision (unjudged, or judged "affects"; a closed verdict
    suppresses it). ``unchecked-citation`` (gr725269: never checked is not
    clean): only when the paper has no recorded notice and was never
    checked. Cites are resolved by :func:`retraction_targets`.
    """
    from precis.export._retraction_marks import RetractionMarks

    marks = cache.setdefault("retraction_marks", RetractionMarks())
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for label, ref in retraction_targets(store, text, cache):
        cited_kind = str(getattr(ref, "kind", "") or "paper")
        open_labels = marks.open_at(store, ref, dc, text)
        if open_labels:
            kind = "retracted-citation"
            message = f"cited {cited_kind} [{label}] is " + "; ".join(open_labels)
        elif (
            not marks.for_paper(store, ref)
            and getattr(ref, "retraction_checked_at", None) is None
        ):
            kind = "unchecked-citation"
            message = f"cited {cited_kind} [{label}] was never checked for retraction"
        else:
            continue
        if message not in seen:
            seen.add(message)
            out.append({"kind": kind, "text": message})
    return out


def chunk_issues(
    integrity_ok: bool,
    claim_trust: dict[str, Any] | None,
    citations: list[dict[str, str]],
) -> list[dict[str, str]]:
    """The one per-chunk issue list behind the ⚠ triangle in the draft
    reader: ``[{"kind", "text"}]``, empty when nothing is wrong. Later
    checks add their findings by appending here; the hover lists them all.
    ``citations`` is :func:`retraction_issues_in`'s per-cite list —
    retracted/notice and never-checked cited papers. Soft trust labels
    (abstract-only / author-vouched) are not issues."""
    issues: list[dict[str, str]] = []
    for h in (claim_trust or {}).get("heads", []):
        if h["label"] == "unsupported":
            issues.append(
                {
                    "kind": "unbacked-claim",
                    "text": f"[{h['head']}] — no supporting source found for this claim",
                }
            )
        elif h["label"] == "unverified":
            issues.append(
                {
                    "kind": "unverified-claim",
                    "text": f"[{h['head']}] — claim not yet verified"
                    + (f": {h['note']}" if h.get("note") else ""),
                }
            )
    issues.extend(citations)
    if not integrity_ok:
        issues.append(
            {
                "kind": "citation-integrity",
                "text": "an unresolved or unheld citation",
            }
        )
    return issues


def claim_trust_for_block(
    # `Any`, not `Store`: unit tests call this with a bare `object()` —
    # the two store-touching calls (`resolve_head_ref_id`/`claim_trust`)
    # are monkeypatched away in every test, so the sentinel never resolves
    # a real attribute (precedent: `briefing_cast._lane_quest`).
    store: Any,
    text: str,
    cache: dict[str, Any],
) -> dict[str, Any] | None:
    """Worst-of claim trust across ``text``'s distinct cite heads —
    the trust-surfaces editor badges, the
    ``claim_trust`` counterpart to :func:`cite_integrity_ok`. ``None`` when
    the block cites nothing shaky (no cite heads, or every resolved head is
    ``clean``). A non-clean head keeps its label — the softer ``abstract``
    (Ⓐ) / ``vouched`` (✍) an ``unacquirable_override`` folds an unverified
    claim to, or ``unverified`` / ``unsupported`` — and the block badge is
    the worst-of (:func:`~precis.taproot.trust.worse_trust`). A head that
    resolves ``clean`` is skipped; one that doesn't resolve to a *finding*
    (a bare paper
    cite, or prose that merely looks like a cite head) is skipped —
    that's ``cite_integrity_ok``'s domain, not trust's.

    ``cache`` (shared across one render's blocks, exactly like
    ``cite_integrity_ok``'s own cache) maps a head to its resolved
    :class:`~precis.taproot.trust.TrustState`, or ``None`` for a head that
    doesn't resolve to a finding — so a claim cited from several blocks in
    this render costs one ``claim_trust`` store round-trip, not N."""
    if "[" not in (text or ""):
        return None  # cheap pre-check: no bracket token, no cite head possible
    from precis.taproot.trust import claim_trust
    from precis_web.claim_render import cite_heads_in, resolve_head_ref_id

    offenders: list[dict[str, Any]] = []
    for head in cite_heads_in(text):
        if head not in cache:
            ref_id = resolve_head_ref_id(store, head)
            cache[head] = claim_trust(store, ref_id) if ref_id is not None else None
        state = cache[head]
        if state is None or state.label == "clean":
            continue
        offenders.append({"head": head, "label": state.label, "note": state.note})
    if not offenders:
        return None
    from precis.taproot.trust import worse_trust

    label = "clean"
    for o in offenders:
        label = worse_trust(label, o["label"])
    return {"label": label, "heads": offenders}


def _prepopulate_trust_cache(store: Store, nodes: list[ChunkNode]) -> dict[str, Any]:
    """Bulk-resolve every distinct cite head across ``nodes`` into
    :func:`claim_trust_for_block`'s cache shape up front — the batch
    counterpart to that function's own lazy per-head ``claim_trust`` call.

    A render window with many distinct hub cites used to cost one FULL
    ``claim_trust`` derivation (~7 round trips once a hub's supporters are
    counted) PER distinct head; pre-warming the shared cache with
    :func:`~precis.taproot.trust.claim_trust_bulk` collapses all of them
    into a handful of bulk queries regardless of head count
    (OPEN-ITEMS.md's "/smartdraft reader" O(all-hubs) TTFB fix). A head
    that never resolves to a finding is simply absent here — the per-node
    loop's lazy ``if head not in cache`` fallback still handles it (one
    no-op resolve, no store hit for an ``fi``-shaped head)."""
    from precis.taproot.trust import claim_trust_bulk
    from precis_web.claim_render import cite_heads_in, resolve_head_ref_id

    head_ref: dict[str, int] = {}
    for n in nodes:
        for head in cite_heads_in(n.text or ""):
            if head in head_ref:
                continue
            ref_id = resolve_head_ref_id(store, head)
            if ref_id is not None:
                head_ref[head] = ref_id
    if not head_ref:
        return {}
    states = claim_trust_bulk(store, head_ref.values())
    return {head: states.get(ref_id) for head, ref_id in head_ref.items()}


def _section_titles_for(
    store: Store,
    nodes: list[ChunkNode],
    status_by_chunk: dict[int, dict[str, Any]],
) -> dict[int, str]:
    """``{chunk_id: heading text}`` for every heading a checker badge's
    scope names (gr553412): a heading node's own text comes free from the
    node itself; a prose block's *enclosing* heading is usually outside
    the rendered window, so those resolve in ONE ``universal_chunks``
    batch — never per-block. Any failure degrades to no titles (the hover
    falls back to a bare "this section"), never a broken render."""
    titles = {n.chunk_id: n.text for n in nodes if n.is_heading}
    missing: list[str] = []
    for n in nodes:
        if n.is_heading:
            continue
        own = status_by_chunk.get(n.chunk_id)
        if not own:
            continue
        sid = own.get("_section_chunk_id")
        if sid is not None and sid not in titles:
            missing.append(handle_registry.format_handle("draft", int(sid), chunk=True))
    if not missing:
        return titles
    try:
        for handle, info in store.drafts.universal_chunks(missing).items():
            parsed = handle_registry.parse(handle)
            if parsed is not None and info.get("text"):
                titles[int(parsed[2])] = str(info["text"])
    except Exception:
        log.warning("section-title lookup for review badges failed", exc_info=True)
    return titles


def review_payloads_for(
    nodes: list[ChunkNode],
    status_by_chunk: dict[int, dict[str, Any]],
    store: Store,
) -> dict[str, dict[str, Any]]:
    """``{dc: payload}`` for every reviewable node in ``nodes`` — scoped to
    the per-request RENDERED set (the middle pane, or one ``/blocks``
    hydration window), never the whole draft, because the integrity,
    claim-trust and retraction flags can all hit the store (``no per-block
    DB hits`` means no per-RENDER-set blowup either — this shares one
    ``integrity_cache``, one ``retraction_cache`` AND one ``trust_cache``
    across the whole call, so a paper/finding cited from several of these
    blocks costs one store hit, not N; the trust cache is additionally
    pre-warmed in bulk up front, see :func:`_prepopulate_trust_cache`).
    Each payload is :func:`review_indicator`'s dict plus ``integrity_ok``
    (5c), ``claim_trust`` (finding-trust-surfaces §3 — ``None`` /
    ``{"label": "unverified"|"unsupported", "heads": [...]}``, worst-of
    across the block's cite heads) and ``issues`` (:func:`chunk_issues`'s
    ``[{"kind", "text"}]`` list behind the ⚠ per-chunk marker —
    unbacked/unverified claim heads, retracted or never-checked cited
    papers, citation-integrity failures)."""
    from precis.export._ref_cache import RefLookupMemo

    integrity_cache: dict[int, bool] = {}
    retraction_cache: dict[Any, Any] = {}
    trust_cache: dict[str, Any] = _prepopulate_trust_cache(store, nodes)
    section_titles = _section_titles_for(store, nodes, status_by_chunk)
    # One lookup memo for the whole rendered window: the two cite checkers
    # resolve the same handles/slugs, and each caches only its own stage —
    # the memo makes ``get_ref``/``resolve_handle`` itself once-per-window
    # (the export's own per-walk answer, ``cited_paper_refs``'s too).
    # ``Any``: the memo is a delegating proxy, not a ``Store`` subclass.
    cite_store: Any = RefLookupMemo(store)
    reviewed = [
        (n, ind)
        for n in nodes
        if (
            ind := review_indicator(
                n.chunk_id, n.chunk_kind, status_by_chunk, section_titles=section_titles
            )
        )
        is not None
    ]
    # The retraction flags in bulk: every cited finding's evidence, then
    # every cited paper's notices, before the per-block loop reads them.
    _prewarm_finding_retractions(store, [n.text for n, _ in reviewed], retraction_cache)
    from precis.export._retraction_marks import RetractionMarks

    marks = retraction_cache.setdefault("retraction_marks", RetractionMarks())
    marks.prefetch(
        store,
        {
            int(ref.id)
            for n, _ in reviewed
            for _label, ref in retraction_targets(cite_store, n.text, retraction_cache)
        },
    )
    out: dict[str, dict[str, Any]] = {}
    for n, ind in reviewed:
        ind["integrity_ok"] = cite_integrity_ok(cite_store, n.text, integrity_cache)
        ind["claim_trust"] = claim_trust_for_block(store, n.text, trust_cache)
        ind["issues"] = chunk_issues(
            ind["integrity_ok"],
            ind["claim_trust"],
            retraction_issues_in(cite_store, n.text, retraction_cache, dc=n.dc),
        )
        out[n.dc] = ind
    return out


#: ``anchored_todos``'s active-first status ordering (open→scheduled→doing→
#: paused, done last), mirrored here so the union of a node's two handle-form
#: groups can be re-ranked before the head request wins the badge.
_REQUEST_STATUS_RANK = {"open": 0, "scheduled": 1, "doing": 2, "paused": 3}


def request_state(row: dict[str, Any]) -> str:
    """The badge state for one ``anchored_todos`` row (gr553306).

    ``failed`` — a ``child-failed:*`` bubble parked the request;
    ``wont-do`` — ``STATUS:won't-do``, a deliberate decline with its own
    neutral badge (REQWS2: it must not wear ``done``'s green tick);
    ``done`` — ``STATUS:done``; ``running`` — a job (``plan_tick``) minted
    or ``STATUS:doing``; else ``queued``. Shared by
    :func:`request_badges_for` and the ``request-ws`` route's dedup
    response so client and badge agree on the word."""
    if row.get("failed"):
        return "failed"
    if row.get("status") == "won't-do":
        return "wont-do"
    if row.get("done"):
        return "done"
    if row.get("started") or row.get("status") == "doing":
        return "running"
    return "queued"


def request_badges_for(
    store: Store, nodes: list[ChunkNode]
) -> dict[str, dict[str, Any]]:
    """``{dc: badge}`` — the per-block pending-request state chip (gr553306):
    a filed change request must be visible on the block it was filed on, or
    the reader can't tell "sent" from "vanished".

    One ``store.drafts.anchored_todos`` call over every node's ``dc``
    handle — the stored ``meta.anchor`` may be a legacy ``¶<base58>``/bare
    base-58 (older mints) or ``dc<id>`` (current), and the store expands a
    ``dc`` input to every stored form through the kept ``chunks.handle``
    column. Rows merge by ``ref_id``; the most-active wins the badge,
    ``extra`` carries the remainder count for the tooltip.

    State comes from :func:`request_state` (queued / running / done /
    wont-do / failed). An ``OPEN:ask-user:*`` yield keeps ``running`` —
    the question text rides the tooltip. Failure must never break the
    render: any store error degrades to no badges."""
    handles = [n.dc for n in nodes if n.dc]
    if not handles:
        return {}
    try:
        groups = store.drafts.anchored_todos(handles)
    except Exception:
        log.warning("request badges lookup failed", exc_info=True)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for n in nodes:
        seen: set[Any] = set()
        reqs: list[dict[str, Any]] = []
        for form in (n.dc,):
            for r in groups.get(form, []):
                rid = r.get("ref_id")
                if rid not in seen:
                    seen.add(rid)
                    reqs.append(r)
        if not reqs:
            continue
        reqs.sort(key=lambda r: _REQUEST_STATUS_RANK.get(r.get("status") or "", 9))
        head = reqs[0]
        out[n.dc] = {
            "state": request_state(head),
            "ref_id": head.get("ref_id"),
            "request": head.get("request") or head.get("title") or "",
            "asking": head.get("asking") or "",
            "fail_reason": head.get("fail_reason") or "",
            "extra": len(reqs) - 1,
        }
    return out


def checker_rollup(
    status_by_chunk: dict[int, dict[str, Any]],
) -> dict[str, dict[str, int]]:
    """``{checker: {"current", "stale", "never"}}`` over every chunk each
    checker could ever apply to — the toolbar dropdown's per-checker
    breakdown (item 8), derived purely from the one whole-draft status
    fetch (no extra query). ``flow``/``cites``/``human`` scope to PROSE
    chunks (``human`` mirrors the ``N/M`` rollup's own prose-only
    denominator — decision 2026-08-02); ``structure``/``adversarial``
    scope to heading chunks; ``toc`` scopes to wherever the map's
    synthetic/real toc row rides (the document's first chunk — always
    exactly one, see ``Store.review_status_for_draft``)."""
    order = (*ALL_PERSONAS, "human", *DOC_PERSONAS)
    counts: dict[str, dict[str, int]] = {
        c: {"current": 0, "stale": 0, "never": 0} for c in order
    }
    for entry in status_by_chunk.values():
        kind = entry.get("_chunk_kind")
        applicable: list[str] = []
        if kind in PROSE_CHUNK_KINDS:
            applicable = ["flow", "cites", "human"]
        elif kind == "heading":
            applicable = ["structure", "adversarial"]
        if "toc" in entry:
            applicable.append("toc")
        for checker in applicable:
            row = entry.get(checker)
            if row is None:
                counts[checker]["never"] += 1
            elif row.get("dirty"):
                counts[checker]["stale"] += 1
            else:
                counts[checker]["current"] += 1
    return counts
