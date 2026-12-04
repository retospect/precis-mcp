"""Drafts — shared library + backend endpoint host for the ``draft`` kind.

``/smartdraft/{ident}`` (``routes/smartdraft.py``) is the sole draft
reader; it imports this module's helpers (``_doc_state``,
``_review_status_by_chunk``, ``_ref_chips``, ``_paper_pdf_missing``,
``_work_items``, …) and reuses the working-set + human-review endpoints
below unchanged. ``GET /drafts/{ident}`` / ``GET /draft/{ident}`` 307 into
smartdraft so bookmarks/quest-links/``/c/<handle>`` deep-links still land.

Tier-A surface (document is *steered*, not hand-typed). Routes served
from here:

* ``GET /drafts`` — 307 into the ``kind=draft`` Drive facet
  (``/drive?k=draft&submitted=1``).
* ``GET /drafts/{ident}`` / ``GET /draft/{ident}`` — 307 into
  ``/smartdraft/{ident}``.
* ``POST /drafts/{ident}/marks`` / ``/around`` / ``/request-ws`` — hand-driven
  working set (``precis_web.draft_eyes``): toggle pen/eye markers on
  paragraphs, bulk-expand a chunk's reference ring into eyes ("around
  here"), file a change request carrying the whole set
  (``meta.working_set``) so the planner tick edits pens grounded in eyes,
  not a single anchor.
* ``POST /drafts/{ident}/human-review`` — ✓ gutter checkbox: sign-off on
  one block (``edit(kind='draft', review='human')``, migration 0086
  ``chunk_review`` ledger). ``POST .../review/retract`` deletes that
  ledger row (default checker ``human``). Distinct from per-heading
  ``POST /drafts/{ident}/review`` ("review ▾", drives
  ``mint_review_fanout``): files review-todos, not ledger rows.
  ``POST .../cites/convert`` dry-runs/applies the taproot living-cite
  backfill.
* ``POST /drafts/{ident}/title`` — renames ``refs.title`` AND the title
  heading chunk in one transaction (``store.drafts.set_draft_title``) so
  search-result name can't drift from the document's.
* ``POST /drafts/{ident}/delete`` — soft-delete, gated on typing the
  name; atomic (ref ``retired_at`` + chunks retired), recoverable.
* ``GET /c/{handle}`` — universal handle → redirect: draft chunk
  (``dc``/``¶``) into smartdraft focused there; paper/other chunk
  (``pc``/``mc``/…) and record handles (``qu``/``me``/…) through the
  ``/r`` resolver. Click target of every ``¶``/``§`` anchor.
* ``GET /preview/chunk/{handle}`` — hover-popover quote for any chunk
  handle (draft or paper/other); backs ``§`` citation hovers.
* Direct-edit/structural routes (``/text``, ``/table``, ``/block…``,
  ``/validate-refs``, ``/ref-search``, ``/figure…``, ``/authors``,
  ``/workspace``, ``/authoring``, ``/fork``, exports) — shared by
  smartdraft's editor UI.
* ``GET .../pdf`` / ``GET .../export.docx`` / ``POST .../export.pdf`` — every
  export path runs one shared draft-level preflight
  (``precis.export.preflight.draft_export_preflight``), so the same draft in
  the same state blocks (or ships) identically whichever button is pressed.
  Open notices appear next to citations. An uncleared figure hard-blocks
  export (``precis.utils.figure_clearance``); ``?placeholder_figures=1``
  waives it (``_figure_clearance_blocked_response``): an image-less figure
  ships as a visible placeholder, an uncleared third-party image ships
  WITHHELD (caption kept, image replaced by a box naming publisher and
  source; never embedded). The overrides are query params on the GET downloads and
  form fields on the PDF-job POST.
  ``POST .../export/start`` is the progress-bar path: it returns the job
  token with **no** draft work in the request (the job's reported stage 1
  is the preflight — draft resolution and figure clearance — then the handler
  builds), and the page polls
  ``GET .../export/status/<token>`` then downloads from
  ``GET .../export/download/<token>`` (``precis_web.export_jobs``). The
  preflight and the retraction-status walk run off the event loop
  (``asyncio.to_thread``) — inline they starve every other request,
  /export/start included (gr493192).
  ``GET .../retraction-status`` (no-network read) and
  ``POST .../retraction-check`` (live re-check, TTL-gated,
  ``force=1`` bypasses) back the export pane; same shared walk. That walk
  also carries DOI completeness/validity (gr690484) on the same two routes' JSON —
  advisory only, never export-gating. ``POST .../doi-fetch`` is the phase-2
  fix action: resolves fetchable cites' DOIs and writes them back.

Rendering is **raw source** (Tier A); §-numbering/cross-ref resolution is
the export engine (Tier B), shared across HTML/LaTeX/Word. KaTeX renders
``$…$`` client-side.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import logging
import re
import shutil
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from markupsafe import Markup
from starlette.background import BackgroundTask

from precis import settings
from precis.draft.scaffolds import DOC_TYPE_BRIEF as _DOC_TYPE_BRIEF

# Unused in this module itself, but re-exported: routes/drive.py and
# routes/smartdraft.py both import _DOC_TYPES from here.
from precis.draft.scaffolds import DOC_TYPES as _DOC_TYPES  # noqa: F401
from precis.draft.scaffolds import SCAFFOLDS as _SCAFFOLDS
from precis.draft.scaffolds import SECTION_STYLES as _SECTION_STYLES
from precis.errors import BadInput
from precis.export import progress
from precis.export._data_package import collect_entry
from precis.export.preflight import draft_export_preflight
from precis.handlers._prio_tag import PRIO_TAG_TO_INT
from precis.quest.review_fanout import ALL_PERSONAS, DOC_PERSONAS, mint_review_fanout
from precis.store._draft_ops import (
    ChunkReviewEntry,
    DraftChunk,
    DraftReviewRow,
    content_sha,
)
from precis.store._draft_review_ops import REVIEW_STALE_THRESHOLD
from precis.store._retraction_ops import Verdict

# The taproot backfill cascade fns (item 5b, "convert to living cites"),
# referenced through THIS module's own names (not ``backfill.``/``canon.``
# attribute lookups) so a test can inject deterministic fakes by
# monkeypatching them here — mirroring ``tests/test_taproot_backfill.py``'s
# injected-cascade-fns pattern, just at the web-route call site instead of a
# direct ``plan_chunk``/``apply_chunk`` call. Each is looked up fresh off
# this module's globals at call time (a bare name reference in a function
# body), so ``monkeypatch.setattr(drafts, "_backfill_extract_claim", fake)``
# takes effect on the next request with no re-import needed.
from precis.taproot.backfill import ChunkBackfill, apply_chunk, plan_chunk
from precis.taproot.canon import block as _backfill_block
from precis.taproot.canon import dedup_judge as _backfill_dedup_judge
from precis.taproot.canon import extract_claim_strict as _backfill_extract_claim
from precis.taproot.canon import merge_confirm as _backfill_merge_confirm
from precis.taproot.reground import verify_atoms_batch as _backfill_verify_atoms


def _backfill_qualify(proposed: str, passage: str) -> QualifyResult:
    """Default qualify: the real one-way qualification dispatch, bound lazily —
    :mod:`precis.taproot.directed` pulls in :mod:`precis.taproot.hub`, which
    this module otherwise touches only at write time (same lazy posture as
    ``backfill._default_qualify``). Looked up fresh off this module's globals
    so tests can monkeypatch it like the other ``_backfill_*`` cascade fns."""
    from precis.taproot.directed import qualify_claim

    return qualify_claim(proposed, passage)


from precis.utils import draft_markup, handle_registry, mentions
from precis.utils.authors import (
    _strip_orcid_bracket,
    author_display,
    normalize_orcid,
    to_author_dicts,
)
from precis.utils.handles import is_ambiguous_record_handle

# Planner tiers a change-request / review can run on, via ``meta.llm_tier``.
# Single-sourced from the router's planner alias map so the
# accepted set — the cloud triad plus the cluster's ``local`` qwen tier — never
# drifts from ``Tag.parse_strict`` or the ``planner_models()`` dropdown.
from precis.utils.llm.router import PLANNER_MODEL_ALIASES as _PLANNER_MODELS
from precis.utils.llm.router import llm_select_from_payload
from precis.utils.table_data import Scalar
from precis.utils.text import slugify
from precis.utils.title_views import title_plain
from precis_web import draft_eyes, smartdraft
from precis_web.auth import current_user
from precis_web.deps import (
    await_dispatch,
    get_runtime,
    get_store,
    redirect_or_error,
    templates,
)
from precis_web.drive_redirects import search_index_redirect
from precis_web.linkify import popover_chip
from precis_web.paper_ident import PAPER_IDENT_KINDS, paper_head
from precis_web.routes.preview import preview

if TYPE_CHECKING:
    from precis.store.store import Store
    from precis.taproot.directed import QualifyResult

router = APIRouter(tags=["drafts"])

log = logging.getLogger(__name__)

#: Bounded ``(ref_id, version) → terms`` cache. ``defined_terms`` is a
#: whole-draft ``string_agg`` + Schwartz-Hearst scan plus the registry
#: ``term`` leaves; on the on-demand row path it would otherwise re-run for
#: every block hydrated. Keyed by the draft's version token, so any chunk
#: edit invalidates it. Tiny LRU. The value is the rich the structured term registry map
#: (``{surface: TermEntry|str}``) that :func:`linkify._highlight_abbrevs`
#: renders as a hover — a bare definition for a glossary/patent term, a rich
#: card (MPN / manufacturer / datasheet) for a manufacturing part.
_ABBREV_CACHE: OrderedDict[tuple[int, int], dict[str, Any]] = OrderedDict()
_ABBREV_CACHE_MAX = 64
#: Guards :data:`_ABBREV_CACHE` — the on-demand per-block hydrate path can
#: run several requests for the same draft concurrently, and an
#: ``OrderedDict``'s move-to-end/popitem aren't atomic against a racing
#: reader/writer without this.
_ABBREV_CACHE_LOCK = threading.Lock()


def _abbrevs_cached(store: Store, ref_id: int, version: int) -> dict[str, Any]:
    """Whole-draft term/abbreviation map (rich records), memoised
    per (draft, version) so the per-row hydrate path doesn't re-scan the whole
    draft each time. Falls back to the plain ``{short: str}`` map for a store
    that predates :meth:`defined_terms` (older FakeStore in tests)."""
    key = (ref_id, version)
    with _ABBREV_CACHE_LOCK:
        hit = _ABBREV_CACHE.get(key)
        if hit is not None:
            _ABBREV_CACHE.move_to_end(key)
            return hit
    drafts = store.drafts
    fn = getattr(drafts, "defined_terms", None) or drafts.defined_abbrevs
    val = fn(ref_id)
    with _ABBREV_CACHE_LOCK:
        _ABBREV_CACHE[key] = val
        _ABBREV_CACHE.move_to_end(key)
        while len(_ABBREV_CACHE) > _ABBREV_CACHE_MAX:
            _ABBREV_CACHE.popitem(last=False)
    return val


#: Bounded ``(ref_id, version) → reading_order`` cache. ``reading_order``
#: is a recursive CTE over the whole draft; without this, every on-demand
#: row hydrate (one HTTP request per block) would re-run it — O(N) per
#: block → O(N²) over a scroll of a 10k-chunk draft. The cached list is
#: immutable (frozen ``DraftChunk`` dataclasses), so it's safe to share.
#: Keyed by the version token, so any chunk create/edit/move invalidates.
_RO_CACHE: OrderedDict[tuple[int, int], list[Any]] = OrderedDict()
_RO_CACHE_MAX = 16
#: Guards :data:`_RO_CACHE` — same race as :data:`_ABBREV_CACHE_LOCK`, one
#: request per hydrated block against the same draft.
_RO_CACHE_LOCK = threading.Lock()


def _reading_order_cached(store: Store, ref_id: int, version: int) -> list[Any]:
    key = (ref_id, version)
    with _RO_CACHE_LOCK:
        hit = _RO_CACHE.get(key)
        if hit is not None:
            _RO_CACHE.move_to_end(key)
            return hit
    val = store.drafts.reading_order(ref_id)
    with _RO_CACHE_LOCK:
        _RO_CACHE[key] = val
        _RO_CACHE.move_to_end(key)
        while len(_RO_CACHE) > _RO_CACHE_MAX:
            _RO_CACHE.popitem(last=False)
    return val


def _doc_state(store: Store, ref: Any) -> tuple[list[Any], int, dict[str, str]]:
    """The whole-draft inputs every render path shares — reading order,
    version token, abbreviations — each memoised per (ref, version) so a
    big draft pays for them once, not once per hydrated block."""
    version = _draft_version(store, ref.id)
    chunk_objs = _reading_order_cached(store, ref.id, version)
    abbrevs = _abbrevs_cached(store, ref.id, version)
    return chunk_objs, version, abbrevs


def _flag(request: Request, name: str) -> bool:
    """A ``?name=1|true|yes`` query toggle on the GET export routes."""
    return request.query_params.get(name) in ("1", "true", "yes")


def _draft_ref(store: Store, ident: str) -> Any:
    """Resolve a draft by slug, numeric ref_id, or universal handle
    (``get_ref`` handles the first two). A ``dr<N>`` record handle reads
    as its ref_id; a ``dc<N>`` chunk handle resolves to the chunk's owning
    draft so every id the MCP prints opens in the browser as-is
    (gr521676). Returns the live ``Ref`` or ``None``."""
    parsed = handle_registry.parse(ident)
    if parsed is not None and parsed[0] == "draft":
        if parsed[1]:  # dc<N> chunk handle → the owning draft
            chunk = store.drafts.get_draft_chunk(ident)
            if chunk is not None:
                return store.get_ref(kind="draft", id=int(chunk.ref_id))
        else:  # dr<N> record handle → its ref_id
            ref = store.get_ref(kind="draft", id=parsed[2])
            if ref is not None:
                return ref
    key: int | str = int(ident) if ident.lstrip("#").isdigit() else ident
    if isinstance(key, str) and key.startswith("#"):
        key = int(key[1:])
    return store.get_ref(kind="draft", id=key)


#: Cap on drafts pulled for the near-miss slug scan — same bounded-corpus
#: posture as ``_suggest_paper_slugs`` (handlers/paper.py).
_SLUG_SUGGEST_CAP = 5000


def _draft_slug_suggestions(store: Store, ident: str) -> tuple[Any | None, list[Any]]:
    """``(auto_open, candidates)`` for a draft ident that resolved to nothing.

    * ``auto_open`` — when ``ident`` is a strict prefix of exactly one live
      draft slug (Reto's ``se-constraint-cad-nanobud`` vs the real
      ``…-buds``), that ref: the reader opens it instead of dead-paging.
    * ``candidates`` — every prefix match plus up to three difflib close
      matches (a one-letter typo), for the error page's did-you-mean list.
      Empty → the caller shows the plain 404.
    """
    ident = ident.strip()
    if len(ident) < 2 or ident.isdigit():
        return None, []
    refs = [r for r in store.list_refs(kind="draft", limit=_SLUG_SUGGEST_CAP) if r.slug]
    prefix = [r for r in refs if str(r.slug).startswith(ident)]
    if len(prefix) == 1:
        return prefix[0], prefix
    by_slug = {str(r.slug): r for r in refs}
    seen = {str(r.slug) for r in prefix}
    out = list(prefix)
    for slug in difflib.get_close_matches(ident, list(by_slug), n=3, cutoff=0.6):
        if slug not in seen:
            out.append(by_slug[slug])
    return None, out[:8]


def _project_id(store: Store, ref_id: int) -> int | None:
    """The draft's owning *live* project todo (the ``draft-of`` target).

    Skips a soft-deleted target: ``links_for`` doesn't filter on the
    destination's ``retired_at``, so a draft whose project todo was
    deleted would otherwise hand back a dead ``parent_id`` and ``put``
    rejects it (NotFound). Returning ``None`` here makes the anchored
    todo a root instead of erroring."""
    for link in store.links_for(ref_id, direction="out", relation="draft-of"):
        dst = int(link.dst_ref_id)
        if store.get_ref(kind="todo", id=dst) is not None:
            return dst
    return None


def _job_parent(store: Store, ref: Any) -> int:
    """The ref a draft-scoped job (export / reMarkable send) should anchor
    under: the owning project todo when linked, else the draft ref itself.

    ``draft`` is a valid :data:`JOB_PARENT_KINDS` member, so a project-less
    draft still parents its job cleanly (progress/result land under the draft
    on the todo page) instead of hard-erroring. Mirrors ``_owner_workspace``'s
    ``pid if pid is not None else ref.id`` fallback."""
    pid = _project_id(store, ref.id)
    return pid if pid is not None else int(ref.id)


#: Tooltip on the red ▲ a cited paper carries when its PDF is held but
#: not on disk where the web process looked (see ``_paper_pdf_missing``).
_MISSING_PDF_WARN = "PDF missing — this cited paper is held but its file isn't on disk"


@dataclass(frozen=True, slots=True)
class RefChip:
    """A rendered reference chip plus the structured discriminant a caller
    can filter on (gr171761) — e.g. smartdraft's ``_cited_sources`` wants
    just the paper-citation chips, and used to sniff for that by testing
    ``'href="/r/paper/'`` against the rendered HTML, which silently breaks
    if the href shape ever changes. ``kind`` is the cited ref's precis kind
    (``"paper"``, ``"memory"``, ``"web"`` for an external URL, …); ``is_chunk``
    is True when the chip navigates into a chunk (``/c/<handle>``) rather
    than a whole-ref view (``/r/<kind>/<id>``) — a distinction ``kind`` alone
    can't carry since a chunk-form handle (``pc10``) still has ``kind ==
    "paper"``.

    Implements ``__html__`` so it renders exactly like the ``Markup`` it
    wraps wherever a chip is printed directly (Jinja templates, ``str()``
    call sites, existing tests)."""

    kind: str
    is_chunk: bool
    html: Markup

    def __html__(self) -> str:
        return str(self.html)

    def __str__(self) -> str:
        return str(self.html)


def _ref_chips(
    text: str, is_missing: Callable[[str, str], bool] | None = None
) -> list[RefChip]:
    """The references a block makes, as terse hover-preview chips — the
    superset grammar (bracket/sigil forms ∪ bare ``kind:ref``), deduped
    by their navigate target so ``§kong24~2`` and ``paper:kong24~2`` (the
    same chunk) collapse to one chip. Each chip carries the cited quote
    on hover (``popover_chip``), tagged with its structured ``(kind,
    is_chunk)`` (:class:`RefChip`) so a caller can filter without parsing
    the rendered HTML. Reuses the shared parser/grammar (DRY).

    ``is_missing(kind, ident)`` — when supplied — flags a cited paper whose
    PDF is missing on disk; its chip then carries a red ▲ marker."""
    seen: set[str] = set()
    chips: list[RefChip] = []

    def _warn(kind: str, ident: str) -> str | None:
        return _MISSING_PDF_WARN if is_missing and is_missing(kind, ident) else None

    def add(
        label: str,
        href: str,
        preview: str | None,
        *,
        kind: str,
        is_chunk: bool,
        warn: str | None = None,
    ) -> None:
        if href in seen:
            return
        seen.add(href)
        chips.append(
            RefChip(kind, is_chunk, popover_chip(label, href, preview, warn=warn))
        )

    def paper(slug: str, chunk: str | None, label: str) -> None:
        # chunk here is the regex group incl. leading ``~`` (or None).
        suffix = f"?chunk={chunk[1:]}" if chunk else ""
        add(
            label,
            f"/r/paper/{slug}{suffix}",
            f"/preview/paper/{slug}{suffix}",
            kind="paper",
            is_chunk=False,
            warn=_warn("paper", slug),
        )

    for ref in draft_markup.parse_references(text):
        if ref.cls == draft_markup.XREF:
            token = ref.target.lstrip("¶")
            # A record-shaped opaque mint needs the same live lookup as a
            # chunk URL. Keep the token's case for the legacy fallback.
            parsed = (
                None
                if is_ambiguous_record_handle(token)
                else handle_registry.parse(token)
            )
            if parsed is not None:
                kind, is_chunk, pk = parsed
                if is_chunk:
                    add(
                        ref.surface or ref.target,
                        f"/c/{token}",
                        f"/preview/chunk/{token}",
                        kind=kind,
                        is_chunk=True,
                    )
                else:
                    add(
                        ref.surface or ref.target,
                        f"/r/{kind}/{pk}",
                        f"/preview/{kind}/{pk}",
                        kind=kind,
                        is_chunk=False,
                        warn=_warn(kind, str(pk)),
                    )
            else:
                add(
                    ref.surface or ref.target,
                    f"/c/{token}",
                    f"/preview/chunk/{token}",
                    kind="chunk",
                    is_chunk=True,
                )
        elif ref.cls == draft_markup.CITE:
            m = mentions.DRAFT_CITE_PATTERN.fullmatch(ref.target)
            if m:
                paper(m.group("slug"), m.group("chunk"), ref.surface or ref.target)
        elif ref.cls == draft_markup.WEB:
            add(ref.surface or ref.target, ref.target, None, kind="web", is_chunk=False)
        else:  # AUTHORING — a bare universal handle [me6184] or [[kind:id]]
            parsed = handle_registry.parse(ref.target)
            if parsed is not None:  # a universal handle → chunk or record
                kind, is_chunk, pk = parsed
                if is_chunk:
                    # Original token, not the normalised form — same
                    # case-sensitivity reasoning as the XREF branch.
                    add(
                        ref.surface or ref.target,
                        f"/c/{ref.target}",
                        f"/preview/chunk/{ref.target}",
                        kind=kind,
                        is_chunk=True,
                    )
                else:
                    add(
                        ref.surface or ref.target,
                        f"/r/{kind}/{pk}",
                        f"/preview/{kind}/{pk}",
                        kind=kind,
                        is_chunk=False,
                        warn=_warn(kind, str(pk)),
                    )
                continue
            m = mentions.REF_PATTERN.fullmatch(ref.target)
            if m and m.group("kind") in mentions.LINKIFY_KINDS:
                k, i = m.group("kind"), m.group("id").lstrip("#")
                add(
                    ref.surface or ref.target,
                    f"/r/{k}/{i}",
                    f"/preview/{k}/{i}",
                    kind=k,
                    is_chunk=False,
                )
    for kind, ident, chunk in mentions.extract_handles(text):
        i = ident.lstrip("#")
        if kind == "paper":  # collapse with the § form (same target)
            paper(i, chunk, f"{kind}:{ident}{chunk or ''}")
            continue
        suffix = f"?chunk={chunk[1:]}" if chunk else ""
        add(
            f"{kind}:{ident}{chunk or ''}",
            f"/r/{kind}/{i}{suffix}",
            f"/preview/{kind}/{i}{suffix}",
            kind=kind,
            is_chunk=False,
        )
    return chips


def provenance_state(text: str) -> str:
    """A paragraph's grounding provenance, for the smartdraft reader's
    per-paragraph colour marker: ``"sourced"`` (cites a corpus paper/patent,
    or computational evidence — :data:`precis.utils.mentions.
    COMPUTED_EVIDENCE_KINDS`), ``"pending"`` (cites a ``[fi<id>]`` finding —
    a source still being chased), or ``"unsourced"`` (no citation at all).
    Keys off each chip's ``kind`` from :func:`_ref_chips` rather than
    re-parsing the citation grammar (DRY — same parser the "Cited sources"
    rail keys off). Unlike that rail, a chunk-form cite (``[pc10]``,
    ``is_chunk=True``) still counts as ``"sourced"`` — a chunk citation is
    real grounding evidence."""
    chips = _ref_chips(text)
    kinds = {c.kind for c in chips}
    if kinds & ({"paper", "patent"} | mentions.COMPUTED_EVIDENCE_KINDS):
        return "sourced"
    if "finding" in kinds:
        return "pending"
    return "unsourced"


#: Request lifecycle ordering for the per-block list: active first, then
#: done/abandoned (which now *persist* so you can click in and debug the
#: LLM run, rather than vanishing on completion).
_REQUEST_ORDER = {"open": 0, "scheduled": 1, "doing": 2, "paused": 3}


def _requests_by_handle(
    store: Store, handles: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """ALL change-request todos anchored at each chunk, grouped by handle —
    the per-block change-request cards. Thin wrapper over
    :meth:`Store.anchored_todos` (moved there so
    :func:`precis_web.draft_links.chunk_links`'s ``flags`` reads the SAME
    query, not a second copy — gripe 178766)."""
    return store.drafts.anchored_todos(handles)


def _list_markers(
    chunk_objs: list[Any],
) -> tuple[dict[str, str], dict[str, bool]]:
    """Bullet/number marker per ``item`` handle (migration 0037).

    A ``ulist``/``olist`` container owns ``item`` children. Returns
    ``(marker, ordered)`` maps keyed by item handle: an ``olist`` child is
    numbered ``1.``, ``2.``, … (1-based among its siblings, honouring the
    container's optional ``meta.start``); a ``ulist`` child — or an orphan
    ``item`` whose container isn't live — gets a ``•`` bullet. Counters key
    on ``parent_chunk_id`` so a nested list restarts independently."""
    kind_by_id = {c.chunk_id: c.chunk_kind for c in chunk_objs}
    counters: dict[Any, int] = {}
    marker: dict[str, str] = {}
    ordered: dict[str, bool] = {}
    for c in chunk_objs:
        if c.chunk_kind != "item":
            continue
        if kind_by_id.get(c.parent_chunk_id) == "olist":
            if c.parent_chunk_id in counters:
                counters[c.parent_chunk_id] += 1
            else:
                parent = next(
                    (p for p in chunk_objs if p.chunk_id == c.parent_chunk_id),
                    None,
                )
                start = int(
                    ((parent.meta if parent else {}) or {}).get("start", 1) or 1
                )
                counters[c.parent_chunk_id] = start
            marker[c.dc] = f"{counters[c.parent_chunk_id]}."
            ordered[c.dc] = True
        else:
            marker[c.dc] = "•"
            ordered[c.dc] = False
    return marker, ordered


# store stays Any: tests pass a hand-rolled fake narrower than Store
def _paper_pdf_missing(store: Any, ident: str) -> bool:
    """A cited paper whose PDF is *held but absent* — the anomaly the reader
    flags. True only when the ref exists, claims a PDF (``pdf_sha256`` set),
    and the corpus-presence ledger says no node holds a fresh copy
    (``Store.pdf_missing``) — a corpus-wide DB read, so the marker no longer
    depends on which corpus roots *this* web process happens to mount
    (the ``corpus_reconcile`` worker keeps the ledger current).

    A stub (no ``pdf_sha256``, queued for fetch) is a known state, not an
    anomaly, so it stays unflagged; so does a paper the ledger has never
    checked (``pdf_missing`` is False for an unswept sha), so the marker can't
    false-fire before the first reconcile sweep. A missing ref returns False
    too. ``ident`` is the chip target — a numeric ref_id (from a ``pa…``
    handle) or a slug (from a ``paper:`` mention); ``get_ref`` resolves both."""
    key: int | str = ident
    stripped = str(ident).lstrip("#")
    if stripped.isdigit():
        key = int(stripped)
    try:
        paper = store.get_ref(kind="paper", id=key)
    except Exception:  # pragma: no cover - defensive (bad ident never 500s the row)
        return False
    sha = getattr(paper, "pdf_sha256", None) if paper is not None else None
    if not sha:
        return False
    return store.pdf_missing(sha)


#: Chunk kinds the inline editor may edit as raw text (slice 2a,
#: me694007). Prose kinds + the verbatim-text kinds
#: (code / listing — you edit their source). Math is not a kind: display math
#: is a `paragraph` carrying `$$…$$`, edited like any other paragraph. Excludes
#: figure and table — both in ``draft_regex.NON_PROSE_KINDS`` (a figure's
#: caption IS hand-editable prose, just via the dedicated caption-form
#: affordance, not this contenteditable path; a table's markdown is
#: regenerated from ``meta.table``) — and the ulist/olist containers, which
#: keep their own affordances.
#: NB: keep the client editable-kinds set (smartdraft/view.html.j2) in sync
#: with this.
_EDITABLE_KINDS = frozenset(
    {
        "paragraph",
        "heading",
        "item",
        "aside",
        "box",
        "callout",
        "term",
        "code",
        "listing",
    }
)
#: Kinds whose text a backspace-merge may append onto — never a heading (would
#: corrupt the title) or a derived/structural block.
_MERGE_KINDS = frozenset({"paragraph", "item", "aside", "box", "callout"})


def _review_status_by_chunk(store: Store, ref_id: int) -> dict[int, dict[str, Any]]:
    """Whole-draft human/checker review-ledger status (migration 0086),
    indexed by ``chunk_id``: ``{chunk_id: {checker: {approved_sha, verdict,
    at, dirty}, ...}}``. One call to ``Store.review_status_for_draft`` per
    request; read-side counterpart to ``/human-review``'s
    write-through-``edit``. Imported by ``routes/smartdraft.py`` for the
    focus block's review status.

    Chunk **absent** = not reviewable (``review_status_for_draft`` drops
    retired/no-``content_sha``/unordered), reader hides its ✓ gutter.
    Chunk **present** with empty per-checker dict = reviewable, never
    reviewed. Carries every checker the ledger has, not just ``'human'``
    (template currently only reads ``'human'``), so a future column reuses
    this payload unchanged.

    Two RESERVED non-checker keys per chunk (leading underscore, can't
    collide with a checker name — ``flow``/``cites``/``structure``/
    ``adversarial``/``human``/``toc``): ``_section_chunk_id`` (nearest
    enclosing HEADING chunk id, ``None`` if none — used to roll a
    paragraph's ``structure``/``adversarial`` state up "via section") and
    ``_chunk_kind``.

    Records are JSON-safe (``at`` ISO-stringified via :func:`_review_entry`)
    since this map serializes via ``tojson``/``JSONResponse``.

    Churn (gr553413): paragraph-kind records carry the changed-token
    fraction between the approved text and the current text in ``churn``,
    plus ``stale`` when it crosses ``REVIEW_STALE_THRESHOLD``. On a
    HEADING chunk the same two fields report the whole SECTION's churn —
    the token-weighted mean over its subtree
    (``Store.sections_churn_map``, applied by
    :func:`_apply_section_churn`) — so a section header's badge can show
    "the section moved a lot" even when the heading text itself is
    untouched. ``toc`` records are exempt: its approval pins to the toc
    digest, not diffable text.

    Render cost: all dirty rows' churns come from ONE
    ``churn_map_since`` call (two queries + the store's churn LRU)
    regardless of how many chunks are dirty."""
    out: dict[int, dict[str, Any]] = {}
    rows = store.drafts.review_status_for_draft(ref_id)
    pairs = [
        (row.chunk_id, row.approved_sha)
        for row in rows
        if row.checker and row.dirty and row.approved_sha is not None
    ]
    churn_map = store.drafts.churn_map_since(pairs) if pairs else {}
    for row in rows:
        entry = out.setdefault(
            row.chunk_id,
            {
                "_section_chunk_id": row.section_chunk_id,
                "_chunk_kind": row.chunk_kind,
            },
        )
        checker = row.checker
        if not checker:
            continue
        # a clean row's reviewed text IS the current text — 0.0 by
        # definition, no reconstruction needed.
        churn: float | None = 0.0
        if row.dirty and row.approved_sha is not None:
            churn = churn_map.get((row.chunk_id, row.approved_sha))
        elif row.dirty:
            churn = None
        entry[checker] = _review_entry(row, churn=churn)
    _apply_section_churn(store, ref_id, out)
    return out


def _apply_section_churn(
    store: Store, ref_id: int, out: dict[int, dict[str, Any]]
) -> None:
    """In-place: for every HEADING block in ``out``, replace each checker
    record's own-text ``churn``/``stale`` with the whole-section measure
    (``Store.sections_churn_map`` — ONE chunks scan + ONE reviews fetch +
    ONE events fetch across every heading, so the cost is constant in the
    number of headings). Shared by ``_review_status_by_chunk`` (GET) and
    ``_review_json`` (POST), so the two answers can't disagree.

    Records skipped: ``toc`` (its approval pins to the toc digest, not
    diffable text) and any record without an ``approved_sha`` — a
    retracted or never-reviewed row has no approved text to have "moved",
    so it keeps ``churn=None`` instead of reading stale at 1.0."""
    eligible = {
        cid: [
            k
            for k in entry
            if not k.startswith("_")
            and k != "toc"
            and isinstance(entry[k], dict)
            and entry[k].get("approved_sha")
        ]
        for cid, entry in out.items()
        if entry["_chunk_kind"] == "heading"
    }
    eligible = {cid: ks for cid, ks in eligible.items() if ks}
    if not eligible:
        return
    checkers = sorted({k for ks in eligible.values() for k in ks})
    per_heading = store.drafts.sections_churn_map(
        ref_id, list(eligible), checkers=checkers
    )
    for cid, ks in eligible.items():
        for checker in ks:
            churn = per_heading.get(cid, {}).get(checker)
            record = out[cid][checker]
            record["churn"] = churn
            record["stale"] = bool(
                churn is not None and churn >= REVIEW_STALE_THRESHOLD
            )


def _review_entry(
    row: ChunkReviewEntry | DraftReviewRow, *, churn: float | None = None
) -> dict[str, Any]:
    """One JSON-safe per-checker review record ``{approved_sha, verdict, at,
    dirty, churn, stale}`` — ``at`` ISO-stringified (a raw ``datetime``
    isn't JSON serializable, and this rides into the skeleton JSON). The
    single shape both :func:`_review_status_by_chunk` and
    :func:`_review_json` build, so the two paths can't drift on
    serializability. ``row`` accepts a
    :class:`~precis.store._draft_ops.DraftReviewRow` too — it duck-types
    the same checker-record fields.

    ``churn`` is the changed-token fraction between the approved text and
    the current text (gr553413, ``Store.churn_since_sha``), ``None`` when
    not computed. ``stale`` fires when a review exists (``approved_sha``),
    the text moved since, and the churn is unmeasurable or at/above
    :data:`~precis.store._draft_review_ops.REVIEW_STALE_THRESHOLD` — the
    badge's "moved a lot" state, distinct from plain ``dirty`` (any edit).
    On HEADING chunks :func:`_review_status_by_chunk` overwrites both
    fields with the whole-section measure after building the record."""
    at = row.at
    stale = bool(
        row.dirty
        and row.approved_sha is not None
        and (churn is None or churn >= REVIEW_STALE_THRESHOLD)
    )
    return {
        "approved_sha": row.approved_sha,
        "verdict": row.verdict,
        "at": at.isoformat() if at is not None and hasattr(at, "isoformat") else at,
        "dirty": row.dirty,
        "churn": churn,
        "stale": stale,
    }


def _review_json(
    store: Store, chunk: DraftChunk | None, status: list[ChunkReviewEntry]
) -> dict[str, Any]:
    """JSON-safe ``{checker: {approved_sha, verdict, at, dirty, churn,
    stale}}`` for the ``/human-review`` POST response — same per-checker
    record (:func:`_review_entry`) ``_review_status_by_chunk`` attaches to
    a row, so POST and GET answers can't disagree: ``churn`` is computed
    here too (one ``churn_map_since`` batch for the chunk's dirty rows —
    ``stale`` never ships without a measured-or-unmeasurable basis), and a
    HEADING chunk gets the whole-section overwrite via the same
    :func:`_apply_section_churn` helper the GET map runs."""
    chunk_id = chunk.chunk_id if chunk is not None else 0
    pairs = [
        (chunk_id, r.approved_sha)
        for r in status
        if r.checker and r.dirty and r.approved_sha is not None
    ]
    churn_map = store.drafts.churn_map_since(pairs) if pairs else {}
    out: dict[str, Any] = {}
    for r in status:
        checker = r.checker
        if not checker:
            continue
        churn: float | None = 0.0
        if r.dirty and r.approved_sha is not None:
            churn = churn_map.get((chunk_id, r.approved_sha))
        elif r.dirty:
            churn = None
        out[checker] = _review_entry(r, churn=churn)
    if chunk is not None and chunk.chunk_kind == "heading":
        wrapper: dict[int, dict[str, Any]] = {
            chunk.chunk_id: {"_chunk_kind": chunk.chunk_kind, **out}
        }
        _apply_section_churn(store, chunk.ref_id, wrapper)
    return out


def _rollup_json(store: Store, ref_id: int) -> dict[str, int]:
    """``{"done": N, "total": M}`` — the toolbar rollup badge data (item 8),
    a thin JSON wrapper over ``Store.review_rollup_for_draft`` (prose-only
    denominator; ``done`` = approved by ``human`` at the current sha).
    Attached to every ledger-mutating JSON response (``/human-review``,
    ``/review/retract``) so the client can refresh the toolbar badge without
    a full page reload."""
    return store.drafts.review_rollup_for_draft(ref_id)


def _connection_chips(conns: list[dict[str, Any]]) -> list[Any]:
    """Render chunk-connection rows (linked refs + dreams) as terse
    hover-preview chips: ``kind:ident — title``, click → the ref. Shared with
    the smartdraft reader's focus "Connections" rail (gripe 178766,
    ``precis_web.draft_links.chunk_links``)."""
    chips: list[Any] = []
    for c in conns:
        kind, ident = c["kind"], c["ident"]
        label = f"{kind}:{ident}"
        if c.get("title"):
            label += f" — {c['title']}"
        chips.append(
            popover_chip(label, f"/r/{kind}/{ident}", f"/preview/{kind}/{ident}")
        )
    return chips


def _parse_author_lines(text: str) -> list[dict[str, str]]:
    """Parse the draft author textarea into ``{name, affiliation?, ror?,
    orcid?}`` entries — one author per line, fields split on ``|`` as
    ``Name [ORCID] | Affiliation | ROR`` (the bracketed ORCID, affiliation
    and ROR optional; extra fields ignored). Blank lines and name-less
    lines dropped. The result is fed through :func:`to_author_dicts`
    (canonical name, keys preserved)."""
    out: list[dict[str, str]] = []
    for raw in (text or "").splitlines():
        parts = [p.strip() for p in raw.split("|")]
        name, orcid = _strip_orcid_bracket(parts[0] if parts else "")
        name = name.strip()
        if not name:
            continue
        entry: dict[str, str] = {"name": name}
        if len(parts) > 1 and parts[1]:
            entry["affiliation"] = parts[1]
        if len(parts) > 2 and parts[2]:
            entry["ror"] = parts[2]
        if orcid:
            entry["orcid"] = orcid
        out.append(entry)
    return out


def _draft_author_lines(ref: Any) -> str:
    """Existing byline rendered back into the textarea's
    ``Name [ORCID] | Affiliation | ROR`` line format for round-trip
    editing."""
    lines: list[str] = []
    for a in getattr(ref, "authors", None) or []:
        name = author_display(a, order="sortable")
        if not name:
            continue
        aff = ror = ""
        if isinstance(a, dict):
            aff = (a.get("affiliation") or "").strip()
            ror = (a.get("ror") or "").strip()
            orcid = normalize_orcid(a.get("orcid"))
            if orcid:
                name = f"{name} [{orcid}]"
        parts = [name]
        if ror:
            parts += [aff, ror]  # keep the position even if aff is blank
        elif aff:
            parts += [aff]
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _work_items(store: Store, ref_id: int) -> list[dict[str, Any]]:
    """Stuck / in-flight work on this draft for the detail panel (Fix A):
    blocked-or-in-flight open todos walked draft→project→subtree. Mirrors
    the MCP outline's "Work in progress" block so a failed enrichment job
    is visible from the draft in the browser too."""
    try:
        items = store.drafts.draft_attached_work(ref_id)
    except Exception:  # pragma: no cover - defensive, never fail the page
        log.warning("drafts: attached-work walk failed for %s", ref_id, exc_info=True)
        return []
    out: list[dict[str, Any]] = []
    for it in items:
        # Parse each ``ask-user[:question]`` tag into its question text (or
        # "" for the bare any-human marker), keeping the raw tag so the
        # inline answer form can strip it on submit. ``resolve_ask_question``
        # de-references a ``see-chunk-N`` redirect to the real overflow prose
        # so the operator sees the actual question, not the slug.
        asks = [
            {
                "tag": t,
                "question": store.drafts.resolve_ask_question(
                    it.todo_id, t[len("ask-user:") :]
                )
                if t.startswith("ask-user:")
                else "",
            }
            for t in it.asks
        ]
        # Attach the failure reason (job_summary) to each failed child job so
        # the operator sees *why* it died right here, not just "failed".
        jobs = [
            {
                "id": jid,
                "status": st,
                "reason": store.drafts.job_fail_reason(jid) if st == "failed" else None,
            }
            for jid, st in it.jobs
        ]
        out.append(
            {
                "todo_id": it.todo_id,
                "title": it.title,
                "blocked": it.blocked,
                "jobs": jobs,
                "asks": asks,
                "ask_tags": list(it.asks),
            }
        )
    return out


#: Document classes + section styles + per-genre scaffolds are shared with
#: the MCP surface — see :mod:`precis.draft.scaffolds` (imported above as
#: ``_DOC_TYPES`` / ``_DOC_TYPE_BRIEF`` / ``_SECTION_STYLES`` / ``_SCAFFOLDS``).


def _owner_workspace(store: Store, ref: Any) -> tuple[int, dict[str, Any]]:
    """The ``(ref_id, meta.workspace)`` that owns this draft's genre/brief:
    the owning project todo if linked, else the draft itself. Returns an
    empty workspace dict when unset or unreadable (defensive — a stub store
    just yields no genre rather than erroring)."""
    pid = _project_id(store, ref.id)
    rid = pid if pid is not None else ref.id
    try:
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s", (rid,)
            ).fetchone()
        meta = (row[0] if row else None) or {}
        return rid, dict(meta.get("workspace") or {})
    except Exception:  # pragma: no cover - defensive (stub store / no pool)
        return rid, {}


def _doc_type(store: Store, ref: Any) -> str:
    """The draft's ``doc_type`` (genre), read from the owning project's
    ``meta.workspace`` (falling back to the draft's own meta). ``""`` when
    unset."""
    return str(_owner_workspace(store, ref)[1].get("doc_type") or "")


def _workspace_targets(store: Store, ref: Any) -> list[int]:
    """Refs whose ``meta.workspace`` should carry the genre/brief: the draft
    AND its owning project todo (if any). Writing both keeps ``_doc_type``
    (reads the project), the planner-prompt brief cascade (the project), and
    the section-prompt preview (reads the draft's own meta) in agreement."""
    targets = [ref.id]
    pid = _project_id(store, ref.id)
    if pid is not None and pid != ref.id:
        targets.append(pid)
    return targets


def _section_styles_for(store: Store, ref: Any) -> list[tuple[str, str]]:
    """The section styles to offer for this draft's genre (empty → no
    dropdown)."""
    return _SECTION_STYLES.get(_doc_type(store, ref), [])


def _chunk_handle(store: Store, handle: str) -> str | None:
    """Canonical ``dc<chunk_id>`` handle for a posted draft-chunk handle.

    The reader may post the bare ``chunks.handle`` (the base-58 chunk
    anchor, e.g. ``u9QG86``) — which ``get_draft_chunk`` resolves but
    ``edit(kind='draft')`` rejects (its guard only accepts the universal handles
    ``dc<chunk_id>`` / legacy ``¶<base58>`` form). Resolve the chunk and
    hand back the ``dc`` handle so the per-heading style / list-kind
    forms reach the handler. ``None`` when the handle resolves to no
    chunk."""
    chunk = store.drafts.get_draft_chunk(handle)
    if chunk is None:
        return None
    return handle_registry.format_handle("draft", chunk.chunk_id, chunk=True)


@router.get("/drafts", response_class=HTMLResponse)
@router.get("/drafts/", response_class=HTMLResponse)
async def index(q: str | None = None) -> Response:
    """Retired into the unified Drive surface (nav restructure) — redirects
    to the ``kind=draft`` facet preset, carrying a live query through so a
    bare ``?q=`` bookmark keeps searching. Mirrors ``routes/papers.py``'s
    WS1b retirement exactly. The reader (``/drafts/{ident}`` and
    everything under it) and the "+ New draft" creation flow
    (``POST /drafts/new``, still fed by :data:`_DOC_TYPES` via
    ``drive.py::_doctypes``) are unaffected.
    """
    return search_index_redirect("/drafts", q)


def _parse_id(body: str) -> int | None:
    """Ref id of the row a create receipt names in its first line.

    The receipt opens ``created todo td<N> (...)``, or ``created todo
    id=<N>`` for a kind without a handle code. Only that line is read: the
    lines below it are next-call hints, and their call form is not a stable
    place to read an id from.
    """
    head = (body or "").split("\n", 1)[0]
    for token in re.split(r"[\s,.()]+", head):
        parsed = handle_registry.parse(token)
        if parsed is not None and not parsed[1]:
            return parsed[2]
    m = re.search(r"\bid=(\d+)\b", head)
    return int(m.group(1)) if m else None


def _parse_tags(raw: str) -> list[str]:
    """Split a free-text tag field (comma / newline separated) into a
    clean, de-duplicated, order-preserving list of display tags. The
    user types loose labels ("CO2 reduction, ORCID 0000-…"); we keep the
    surface text for the planner's seed block and derive ``topic:`` axis
    tags separately (:func:`_topic_tags`)."""
    parts = re.split(r"[,\n]+", raw or "")
    out: list[str] = []
    for p in parts:
        t = p.strip()
        if t and t not in out:
            out.append(t)
    return out


def _topic_tags(labels: list[str]) -> list[str]:
    """Map free-text seed labels to ``topic:<slug>`` axis tags so the
    project is queryable (``search(tags=['topic:…'])``). Slugged like a
    draft slug; blanks dropped."""
    out: list[str] = []
    for label in labels:
        slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:40]
        tag = f"topic:{slug}" if slug else ""
        if tag and tag not in out:
            out.append(tag)
    return out


@router.post("/drafts/new")
async def new_draft(
    request: Request,
    title: str = Form(...),
    slug: str = Form(""),
    summary: str = Form(""),
    doctype: str = Form("paper"),
    profile: str = Form(""),
    cfp: str = Form(""),
    seeds: str = Form(""),
    tags: str = Form(""),
) -> Response:
    """Create a draft from the /drafts page. Draft is 1:1 with a project:
    mints the owning strategic ``todo`` (workspace + optional brief), then
    the draft under it, lands on the new reader. ``slug`` derives from
    title when blank.

    ``doctype`` (paper/patent/report/…) → ``meta.workspace.doc_type``;
    its guidance line becomes the project brief (planner's
    ``## Project context``).

    ``summary`` is the project todo's body (planner's ``## Body`` every
    tick — the **initial prompt**, not just standing context).
    ``meta.llm_tier='opus'`` arms the dispatcher's auto-run, so the
    planner starts on next ``dispatch`` pass.

    ``cfp`` (proposal doctype only): slug/id of a call-for-proposal
    attached via ``has-requirement`` — planner mirrors its required
    sections/word limits. ``seeds`` (free text) + ``tags``: starting
    material, stored at ``meta.workspace.extra['seeds']`` (→ planner's
    ``## Seed material``); tags also become ``topic:`` axis tags."""
    title = title.strip()
    if not title:
        return RedirectResponse(url="/drafts", status_code=303)
    # A title alone is not enough to write a document from: the description
    # IS the planner's initial prompt, and ``meta.llm_tier='opus'`` arms the
    # auto-writer the moment the draft is created. Require it (the client also marks the
    # field ``required``, but that is bypassable) rather than silently
    # falling back to a "Write a <doctype> titled …" instruction that sets
    # the planner writing from just the title.
    summary = summary.strip()
    if not summary:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "title": "New draft error",
                "detail": (
                    "A description is required — a title alone isn't enough to "
                    "write a document from. Describe what to write; it becomes "
                    "the writer's initial prompt."
                ),
                "status": 400,
            },
            status_code=400,
        )
    slug = slugify(slug.strip() or title, max_len=40, default="draft")
    workspace: dict[str, Any] = {"path": f"projects/{slug}", "format": "tex"}
    doctype = doctype.strip() or "paper"
    if doctype in _DOC_TYPE_BRIEF:
        workspace["doc_type"] = doctype
    # Poster branding: the picker preselects the owner's default
    # kind='profile'; the choice pins meta.workspace.poster.profile —
    # the first rung of the export resolution order (slice 6).
    # The submitted value must name one of the requester's own profiles
    # (gr490266): a forged id/name for another owner's profile is refused,
    # and the resolved numeric id is what gets pinned.
    profile_sel = profile.strip()
    if doctype == "poster" and profile_sel:
        from precis import profiles

        user = current_user(request)
        owned = (
            profiles.resolve_profile_ref(
                get_store(request), profile_sel, owner=user.login
            )
            if user is not None
            else None
        )
        if owned is None:
            return templates.TemplateResponse(
                request,
                "error.html.j2",
                {
                    "title": "New draft error",
                    "detail": (
                        f"Branding profile {profile_sel!r} is not one of your "
                        "profiles. Pick one from the list, or create it under "
                        "/account."
                    ),
                    "status": 400,
                },
                status_code=400,
            )
        workspace["poster"] = {"profile": int(owned.id)}
    # The brief is the planner's standing ``## Project context`` — the
    # document-type register/voice guidance only. The user's description is
    # the *ask*, so it rides as the todo body below (and cascades to child
    # ticks the planner mints), not buried here as background context.
    guidance = _DOC_TYPE_BRIEF.get(doctype, "")
    if guidance:
        workspace["brief"] = guidance

    # Seed "things to read": free text + loose tag labels. Stored under
    # the workspace's forward-compat ``extra`` so it cascades to every
    # planner tick (rendered as the ``## Seed material`` block). The tag
    # labels also map to ``topic:`` axis tags on the project root so the
    # whole project surfaces under ``search(tags=['topic:…'])``.
    seed_text = seeds.strip()
    tag_labels = _parse_tags(tags)
    if seed_text or tag_labels:
        workspace["seeds"] = {"text": seed_text, "tags": tag_labels}

    # The description IS the planner's initial prompt: it becomes the
    # project todo's body (``refs.title`` → the ``## Body`` block read by
    # ``plan_tick``). It is required (guarded above), so there is no
    # title-only fallback. ``meta.llm_tier='opus'`` is the closed-vocab
    # auto-run field the dispatcher keys on to mint the first ``plan_tick``
    # job (no ``meta.executor``).
    task_text = summary

    # 1) project root that owns the workspace + drives the planner. No
    # explicit rotation_root= needed — a root todo with meta.workspace
    # set is auto-stamped as a strategic root by TodoHandler.put (§M
    # facet normalization); llm_tier is explicit here because the
    # put()-time auto-default only fires for a *parented* child, not a
    # fresh root.
    project_tags = [*_topic_tags(tag_labels)]
    body, is_error = await await_dispatch(
        request,
        "put",
        {
            "kind": "todo",
            "text": task_text,
            "tags": project_tags,
            "meta": {"workspace": workspace, "llm_tier": "opus"},
        },
    )
    project_id = None if is_error else _parse_id(body)
    if is_error or project_id is None:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "title": "New draft error",
                "detail": body
                if is_error
                else f"could not resolve project id:\n{body}",
                "status": 400,
            },
            status_code=400,
        )

    # 2) the draft, bound 1:1 to that project.
    body2, is_error2 = await await_dispatch(
        request,
        "put",
        {
            "kind": "draft",
            "id": slug,
            "title": title,
            "project": project_id,
            "meta": {"workspace": workspace},
        },
    )
    if is_error2:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {"title": "New draft error", "detail": body2, "status": 400},
            status_code=400,
        )

    # 2a) proposal: attach the call-for-proposal via ``has-requirement`` so
    #     the planner mirrors its required sections + word limits (there is
    #     no fixed proposal scaffold; the call dictates the structure — see
    #     precis-proposal-help). Best-effort: a bad/stale cfp slug must not
    #     lose the already-created draft, so we log and carry on (the user
    #     can re-link from the proposal reader / MCP).
    cfp_ident = cfp.strip()
    if doctype == "proposal" and cfp_ident:
        _, link_err = await await_dispatch(
            request,
            "link",
            {
                "kind": "todo",
                "id": project_id,
                "target": f"cfp:{cfp_ident}",
                "rel": "has-requirement",
            },
        )
        if link_err:
            log.warning(
                "drafts: has-requirement link project=%s → cfp:%s failed",
                project_id,
                cfp_ident,
            )

    # 2b) scaffold the genre's standard sections: append
    #     styled headings for the picked doc_type, so the author lands on a
    #     skeleton to fill and each section's style skill fires as they
    #     write. Best-effort — never fail draft creation on the scaffold.
    sections = _SCAFFOLDS.get(doctype, [])
    if sections:
        store = get_store(request)
        draft_ref = store.get_ref(kind="draft", id=slug)
        if draft_ref is not None:
            try:
                _, scaffold_err = await await_dispatch(
                    request, "edit", {"kind": "draft", "id": slug, "scaffold": doctype}
                )
                if scaffold_err:  # pragma: no cover - defensive
                    log.warning("drafts: scaffold rejected for %s", slug)
            except Exception:  # pragma: no cover - defensive
                log.warning("drafts: scaffold failed for %s", slug, exc_info=True)
    return RedirectResponse(url=f"/drafts/{slug}", status_code=303)


_DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

#: How many cites the retraction-watch button re-checks in ONE press
#: (``retraction_check_route``) — a big draft is one Crossref round-trip
#: per uncached cite, and this is a synchronous request a human is
#: deliberately waiting on — sync-with-a-cap for v1, rather than promoting
#: the walk to a background job.
#: Chosen so a cold-cache walk stays well under a minute. This is a budget,
#: not a horizon: ``precis.export.retraction.select_for_check`` picks the
#: neediest cites, so a draft with more cites than this is walked over
#: several presses rather than having its tail stranded.
_RETRACTION_CHECK_CAP = 40

#: Overall wall-clock budget for one retraction-watch walk. habanero's
#: per-call Crossref timeout bounds a single request, not the whole loop
#: over ``_RETRACTION_CHECK_CAP`` cites — this is the backstop so a slow or
#: half-dead Crossref can never pin the request (or its worker thread)
#: open indefinitely.
_RETRACTION_CHECK_BUDGET_S = 90.0


def _crossref_mailto() -> str | None:
    """Crossref polite-pool contact for a retraction re-check.

    Falls back to ``PRECIS_UNPAYWALL_EMAIL`` when the Crossref-specific
    ``PRECIS_CROSSREF_MAILTO`` is unset — both are just a contact email
    Crossref uses to route a request into the *polite* pool, and the
    difference is not cosmetic: without a mailto a
    ``_RETRACTION_CHECK_CAP``-wide walk hits the throttled anonymous pool,
    where a single cite can stall 60s+ and the whole walk overruns
    ``_RETRACTION_CHECK_BUDGET_S`` (measured 94s vs 13s with a mailto,
    2026-08-12). That overrun times the button out every press, so the
    throttled head cite never stamps and the walk re-picks the same batch
    forever. ``PRECIS_UNPAYWALL_EMAIL`` is a real configured contact, so
    preferring it over ``None`` is what actually lets the walk complete.

    Read fresh per call (not cached at import) so rotating it in ops
    doesn't need a process restart."""
    return settings.get_str("contact.crossref_mailto") or settings.get_str(
        "contact.polite_email"
    )


def _retraction_paper_json(paper: Any) -> dict[str, Any]:
    """One ``CitedPaper`` (``precis.export.retraction``) as JSON — the
    shape both the read-only status route and the check-now route hand
    the export pane, so the client renders off one shape regardless of
    which one answered. Carries the DOI completeness/validity fields
    (gr690484) alongside the
    retraction ones — one walk, two signals."""
    checked_at = paper.checked_at
    doi_validated_at = paper.doi_validated_at
    return {
        "ref_id": paper.ref_id,
        "slug": paper.slug,
        # gr515227: rendered via Alpine x-text / :title — plain view, so
        # a markup-carrying paper title shows words, not raw <sub>/<sup>.
        "title": title_plain(paper.title) + paper.reference_label,
        "status": paper.status,
        "label": paper.label,
        "blocks": paper.blocks,
        "never_checked": paper.never_checked,
        "checked_at": checked_at.isoformat()
        if hasattr(checked_at, "isoformat")
        else checked_at,
        "doi": paper.doi,
        "doi_presence_label": paper.doi_presence_label,
        "doi_fetchable": paper.doi_fetchable,
        "doi_entry_type_note": paper.doi_entry_type_note,
        "doi_status": paper.doi_status,
        "doi_never_validated": paper.doi_never_validated,
        "doi_validated_at": doi_validated_at.isoformat()
        if hasattr(doi_validated_at, "isoformat")
        else doi_validated_at,
    }


def _retraction_report_json(report: Any) -> dict[str, Any]:
    """JSON body for ``DraftRetractionReport`` — shared by
    ``retraction_status_route`` (read, ``check=False``) and
    ``retraction_check_route`` (``check=True``)."""
    from precis.export.retraction import retraction_coverage_entries

    return {
        "ok": True,
        "coverage_entries": {
            scope: retraction_coverage_entries(report, scope)
            for scope in ("none", "stale", "all")
        },
        "checked": report.checked,
        "summary": report.summary(),
        "coverage": report.coverage_summary(),
        # gr690851: the published upgrades of cited preprints — the pane
        # renders this as a "N upgraded to a published version" segment.
        "upgraded_preprints": [
            _retraction_paper_json(p) for p in report.upgraded_preprints
        ],
        "recent_count": report.recent_count,
        # Always False now (retractions are marked, not blocked); kept so
        # older pane scripts reading the key keep working.
        "blocks_export": report.blocks_export,
        "total": len(report.papers),
        # The full cited-paper set — the export pane's citation-health
        # summary (smartdraft/view.html.j2) links its leading "N cited
        # papers" segment to this list, alongside the per-bucket sublists
        # already shipped below (missing_doi / unchecked / doi_unvalidated).
        "papers": [_retraction_paper_json(p) for p in report.papers],
        "retracted": [_retraction_paper_json(p) for p in report.retracted],
        "soft": [_retraction_paper_json(p) for p in report.soft],
        "unchecked": [_retraction_paper_json(p) for p in report.unchecked],
        "unresolved": report.unresolved,
        # DOI completeness/validity — advisory only, never affects
        # any export block. See gr690484.
        "missing_doi": [_retraction_paper_json(p) for p in report.missing_doi],
        "doi_invalid": [_retraction_paper_json(p) for p in report.doi_invalid],
        "doi_unvalidated": [_retraction_paper_json(p) for p in report.doi_unvalidated],
    }


def _figure_clearance_blocked_response(
    request: Request, blocked: list[Any], total: int
) -> Response:
    """The shared "export blocked — uncleared figure" page for every export
    path (the ``/pdf`` GET, the ``.docx`` GET, the PDF-job POST).

    An uncleared figure (no image yet, or a third-party image whose permission isn't
    granted / has expired) must not ship in a finished artifact. The only
    way past is per-check and explicit: ``placeholder_figures=1`` (query on
    the GET downloads, form field on the PDF job) lets an *image-less* figure
    ship as a visible placeholder and an uncleared third-party image ship
    withheld (never embedded); the final document still needs the permission
    granted or renewed."""
    slugs = ", ".join(f.dc for f in blocked)
    return templates.TemplateResponse(
        request,
        "error.html.j2",
        {
            "title": "Export blocked — uncleared figure",
            "status": 409,
            "detail": (
                f"This draft has {len(blocked)} of {total} figure(s) not "
                f"cleared to ship: {slugs}. An uncleared figure (no image "
                "yet, or a third-party image whose permission isn't granted "
                "or has expired) must not ship in a finished document, so it "
                "hard-stops by default.\n\n"
                "An image-less figure can ship as a visible placeholder and an "
                "uncleared third-party image can ship withheld (caption kept, "
                "image replaced by a box naming the publisher and source): "
                "tick 'allow placeholder figures' in the export panel, or add "
                "placeholder_figures=1 to this request (downloads: query "
                "param; PDF job: form field). The final document must clear "
                "them: grant or renew the permission."
            ),
        },
        status_code=409,
    )


def _safe_retraction_report(store: Store, ref: Any, **kw: Any) -> Any | None:
    """``draft_retraction_report`` wrapped defensively — a failure inside
    the walk must never take down the export it's gating or the reader
    the watch button lives on. Returns ``None`` on any exception; callers
    treat that as "no report available" and fail OPEN (never block an
    export on a check that itself couldn't run) — this is a best-effort
    safety net, not a compliance gate, and the worse outcome is "every
    export 500s", not "a rare retracted cite doesn't get flagged".

    The fail-open direction is a deliberate trade and the one thing to
    re-argue if this gate ever becomes a compliance requirement rather
    than an integrity nudge: a walk that cannot run produces no verdict,
    and refusing every export on an unavailable checker would wedge the
    user for a reason they cannot act on. The failure is logged loudly
    instead."""
    from precis.export.retraction import draft_retraction_report

    try:
        return draft_retraction_report(store, ref, **kw)
    except Exception:
        log.error(
            "drafts: retraction report failed for draft=%s — treating as "
            "unavailable (see _safe_retraction_report's KNOWN BUG note)",
            getattr(ref, "id", None),
            exc_info=True,
        )
        return None


@router.get("/drafts/{ident}/export.docx")
async def export_docx_route(request: Request, ident: str) -> Response:
    """Synchronous .docx export: renders the draft, streams it back.
    Toolchain-free (python-docx); rendering runs off the event loop.

    Default ``citations=endnote`` emits EndNote *Cite While You Write*
    fields (``ADDIN EN.CITE`` + ``EN.REFLIST``) — the travelling library,
    so a co-author's EndNote picks the references up; Word without the
    add-in still shows each field's cached ``[n]`` text. ``?citations=plain``
    is the numbered ``[n]`` + References section with no fields at all;
    ``word`` is Word's own ``CITATION`` fields and ``zotero`` Zotero's
    ``ADDIN ZOTERO_ITEM`` fields; an unknown value falls back to ``endnote``. ``?notes=0|1`` puts the cited passages
    into the EndNote records (default: on for ``audience=dev``, off for
    ``external``).

    ``?links=0`` drops the small ``doi`` / library-search hyperlink runs
    after each ``[n]`` marker (a submission copy); default on.

    ``?labels=full`` spells out and capitalises cross-reference labels
    (``Figure 1``, ``Table 1``, ``Section 2``, ``Equation (3)``); the
    default ``short`` prints ``fig. 1``, ``table 1``, ``section 2``,
    ``Eq. (3)``. An unknown value falls back to ``short``.

    The download name carries a UTC stamp (``<slug>-YYYYMMDD-HHMMZ``) so
    successive exports of one draft stay distinguishable on disk.

    ``?sources=1`` returns a ``.zip`` instead: the ``.docx`` plus a
    ``sources/`` folder of every cited paper/datasheet PDF the host holds
    (Word can't inline-embed PDF pages the way compiled-PDF export can),
    with a ``manifest.txt`` for anything not located.

    Retraction labels use stored notice decisions. Legacy clients may pass
    ``?ignore_retractions=1`` to include the historic audit entry in a source bundle.
    """
    from precis.export.docx import export_docx

    # Under the async export job the runner resolved the draft on a
    # per-job RefLookupMemo (``export_store``) warmed by the preflight's
    # body render — reuse it so this render doesn't re-read the same refs.
    store = request.scope.get("export_store") or get_store(request)
    # Under the async export job the runner already resolved (and gated)
    # the draft in stage 1 — reuse it rather than looking it up twice;
    # a direct GET finds nothing in scope and does the lookup itself.
    ref = request.scope.get("export_ref") or _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)

    audience = request.query_params.get("audience", "dev")
    blocked = await _audience_blocked_response(request, store, ref, audience)
    if blocked is not None:
        return blocked

    ignore_retractions = _flag(request, "ignore_retractions")
    placeholder_figures = _flag(request, "placeholder_figures")
    # Off the event loop: the gate walks render the draft body and resolve
    # every cited ref — tens of seconds on a big draft. Under the async job
    # the runner already ran it as stage 1 and stashed the verdict in the
    # request scope, so only a direct GET pays it here.
    pf: Any = request.scope.get("export_preflight")
    if pf is None:
        pf = await asyncio.to_thread(
            draft_export_preflight,
            store,
            ref,
            ignore_retractions=ignore_retractions,
            placeholder_figures=placeholder_figures,
        )
    if pf.figures_blocked:
        return _figure_clearance_blocked_response(
            request, pf.figures_blocked, pf.clearance_total
        )
    # The override is deliberate and meant to be rare — leave a trace. A
    # server log line alone isn't enough (gone by the time anyone reads the
    # export), so it's also recorded in the sources appendix below
    # (``?sources=1`` only — see build_sources_zip's retraction_override).
    retraction_override = pf.retraction_override
    if retraction_override:
        log.warning(
            "drafts: export override — draft=%s (%s) retracted cites=%s",
            ref.id,
            ref.slug,
            [p.slug for p in retraction_override],
        )

    from precis.export import CITATION_MODES

    citations = request.query_params.get("citations", "endnote")
    if citations not in CITATION_MODES:
        citations = "endnote"
    # The cross-reference label style is a two-value choice; anything else
    # falls back to the default rather than reaching the exporter.
    xref_labels = request.query_params.get("labels", "short")
    if xref_labels not in ("short", "full"):
        xref_labels = "short"
    # Research notes ride in the EndNote records: on for the author copy,
    # off for an external one unless ``?notes=1`` asks for them.
    notes_q = request.query_params.get("notes")
    research_notes = (
        audience != "external" if notes_q is None else notes_q in ("1", "true", "yes")
    )
    links = _links_wanted(request)
    with_sources = request.query_params.get("sources") in ("1", "true", "yes")
    name = f"{ref.slug or ref.id}-{_export_stamp()}"
    work = Path(tempfile.mkdtemp(prefix="precis-docx-"))
    out = work / f"{name}.docx"
    try:
        docx_result = await asyncio.to_thread(
            export_docx,
            store,
            ref,
            target_path=out,
            citations=citations,
            xref_labels=xref_labels,
            research_notes=research_notes,
            withheld_figures=pf.withheld_handles,
            doi_links=links,
            library_links=links,
            claim_appendix=_claims_wanted(request),
            record_lint=False,
            audience=audience,
        )
    except BadInput as exc:
        return _export_input_blocked_response(request, exc)
    if not with_sources:
        if audience == "external":
            zip_path = work / f"{name}-bundle.zip"
            await asyncio.to_thread(
                _bundle_supplement, zip_path, work / "supplement.zip", report=out
            )
            return FileResponse(
                zip_path, filename=zip_path.name, media_type="application/zip"
            )
        return FileResponse(out, filename=f"{name}.docx", media_type=_DOCX_MEDIA)

    from precis.export.sources import build_sources_zip

    zip_path = work / f"{name}-bundle.zip"
    await asyncio.to_thread(
        build_sources_zip,
        store,
        ref,
        zip_path,
        cited_slugs=docx_result.cited_slugs,
        report_path=out,
        retraction_override=retraction_override,
    )
    if audience == "external":
        await asyncio.to_thread(_bundle_supplement, zip_path, work / "supplement.zip")
    return FileResponse(
        zip_path, filename=f"{name}-bundle.zip", media_type="application/zip"
    )


@router.get("/drafts/{ident}/papers.zip")
async def papers_zip_route(request: Request, ident: str) -> Response:
    """Zip up the draft's cited paper/datasheet PDFs + a manifest.

    Resolves the draft's cited sources (the exact bibliography set) to the
    PDFs *this host* holds and streams them as a ``.zip`` with a
    ``manifest.txt`` bibliography. Sources the host can't locate are listed
    in the manifest (the corpus is a per-host mount, so a bundle can be
    legitimately incomplete)."""
    from precis.export.sources import build_sources_zip

    store = request.scope.get("export_store") or get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)
    name = str(ref.slug or ref.id)
    zip_path = Path(tempfile.mkdtemp(prefix="precis-papers-")) / f"{name}-papers.zip"
    await asyncio.to_thread(build_sources_zip, store, ref, zip_path)
    return FileResponse(
        zip_path, filename=f"{name}-papers.zip", media_type="application/zip"
    )


@router.post("/drafts/{ident}/export.pdf")
async def export_pdf_route(request: Request, ident: str) -> Response:
    """Start a ``draft_export`` job (LaTeX → PDF). The job runs on a
    worker; its progress logs + result land under the draft's project on
    the todo page. Redirects back to the reader.

    A ``sources=1`` form field additionally bundles every cited
    paper/datasheet PDF the worker holds as a ``pdfpages`` appendix.

    ``retraction_check=stale`` (default) refreshes citations older than 30
    days in the worker. ``all`` forces every citation and ``none`` reads stored
    state. The document shows any open notice at its citation.
    """
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)
    form = await request.form()
    audience = str(form.get("audience") or "dev")
    blocked = await _audience_blocked_response(request, store, ref, audience)
    if blocked is not None:
        return blocked
    with_sources = str(form.get("sources") or "") in ("1", "true", "yes", "on")
    ignore_retractions = str(form.get("ignore_retractions") or "") in (
        "1",
        "true",
        "yes",
        "on",
    )
    placeholder_figures = str(form.get("placeholder_figures") or "") in (
        "1",
        "true",
        "yes",
        "on",
    )

    # Same reason as the .docx route: the gate walks are slow enough to
    # pin the event loop if they run inline here.
    pf = await asyncio.to_thread(
        draft_export_preflight,
        store,
        ref,
        ignore_retractions=ignore_retractions,
        placeholder_figures=placeholder_figures,
    )
    if pf.figures_blocked:
        return _figure_clearance_blocked_response(
            request, pf.figures_blocked, pf.clearance_total
        )
    retraction_override_used = bool(pf.retraction_override)
    if retraction_override_used:
        log.warning(
            "drafts: export override — draft=%s (%s) retracted cites=%s",
            ref.id,
            ref.slug,
            [p.slug for p in pf.retraction_override],
        )

    slug = str(ref.slug or ref.id)
    params: dict[str, Any] = {"draft": slug}
    scope = str(form.get("retraction_check") or "stale")
    if scope not in {"none", "stale", "all"}:
        return JSONResponse({"error": "invalid retraction_check"}, status_code=400)
    if scope != "none":
        params["retraction_check"] = scope
    idem = f"draft_export:{slug}"
    if with_sources:
        params["include_sources"] = True
        idem = f"draft_export:{slug}:sources"
    if audience == "external":
        params["audience"] = audience
        idem += ":external"
    if ignore_retractions:
        params["ignore_retractions"] = True
    # Thread the figure waiver through to the job so its identical clearance
    # gate lets the same image-less figures ship as placeholders (the route
    # only preflighted; the job is the enforcing surface).
    if placeholder_figures:
        params["placeholder_figures"] = True
    idem += f":retractions-{scope}:override-{int(ignore_retractions)}"
    return await redirect_or_error(
        request,
        "put",
        {
            "kind": "job",
            "job_type": "draft_export",
            "parent_id": _job_parent(store, ref),
            "params": params,
            "idem_key": idem,
        },
        redirect=f"/drafts/{ident}",
        error_title="PDF export error",
    )


@router.get("/drafts/{ident}/retractions/{dc}")
async def retraction_review_page(request: Request, ident: str, dc: str) -> Response:
    """Show notice decisions for the cited papers in this block."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    chunk = store.drafts.get_draft_chunk(dc) if ref is not None else None
    if chunk is None or chunk.ref_id != ref.id or chunk.retired:
        return JSONResponse({"error": "Draft block not found"}, status_code=404)
    sha = content_sha(chunk.text)
    verdicts = store.retraction_verdicts(chunk.chunk_id, sha)
    papers = {
        paper.id: paper
        for _, paper in smartdraft.retraction_targets(store, chunk.text, {})
    }
    rows = [
        (paper, notice, verdicts.get((paper.id, notice.id)))
        for paper in papers.values()
        for notice in store.retraction_notices(paper.id)
    ]
    return templates.TemplateResponse(
        request,
        "smartdraft/retractions.html.j2",
        {
            "ident": ident,
            "chunk": chunk,
            "sha": sha,
            "rows": rows,
            "can_judge": current_user(request) is not None,
        },
    )


@router.post("/drafts/{ident}/retractions/{dc}")
async def record_retraction_review(
    request: Request,
    ident: str,
    dc: str,
    paper_id: int = Form(...),
    notice_id: int = Form(...),
    sha: str = Form(...),
    action: str = Form(...),
    note: str = Form(...),
    proposed_verdict: str = Form(""),
) -> Response:
    """Analyse, judge, propose or close a notice for a live citation."""
    from precis.graph.garden import retraction

    user = current_user(request)
    if user is None:
        return JSONResponse({"error": "Sign in to record a decision"}, status_code=401)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    chunk = store.drafts.get_draft_chunk(dc) if ref is not None else None
    if chunk is None or chunk.ref_id != ref.id or chunk.retired:
        return JSONResponse({"error": "Draft block not found"}, status_code=404)
    if content_sha(chunk.text) != sha:
        return JSONResponse(
            {"error": "The block changed. Reload the review."}, status_code=409
        )
    if not note.strip():
        return JSONResponse({"error": "Enter a reason or analysis"}, status_code=422)
    papers = {
        paper.id for _, paper in smartdraft.retraction_targets(store, chunk.text, {})
    }
    notice = next(
        (n for n in store.retraction_notices(paper_id) if n.id == notice_id), None
    )
    if paper_id not in papers or notice is None:
        return JSONResponse(
            {"error": "Notice is not attached to this citation"}, status_code=404
        )
    if action == "analyse":
        store.analyse_retraction(notice_id, note.strip(), user.login)
    elif action in ("judge", "propose") and proposed_verdict in (
        "unaffected",
        "affects",
    ):
        verdict = cast(Verdict, proposed_verdict)
        if not notice.analysis:
            return JSONResponse(
                {"error": "Record an analysis before judging"}, status_code=409
            )
        if action == "propose":
            proposal_id = retraction.propose(
                store,
                chunk,
                paper_id,
                notice,
                verdict,
                note.strip(),
                user.login,
            )
            return JSONResponse(
                {"proposal_id": proposal_id}, status_code=201 if proposal_id else 409
            )
        if not store.judge_retraction_use(
            notice_id,
            paper_id,
            chunk.chunk_id,
            sha,
            verdict,
            note.strip(),
            user.login,
        ):
            return JSONResponse(
                {"error": "Citation changed or already judged"}, status_code=409
            )
    elif action == "close":
        if not store.close_retraction_use(
            notice_id, paper_id, chunk.chunk_id, sha, note.strip(), user.login
        ):
            return JSONResponse(
                {"error": "No affecting verdict to close"}, status_code=409
            )
    else:
        return JSONResponse(
            {"error": "Invalid review action or verdict"}, status_code=422
        )
    return RedirectResponse(url=str(request.url.path), status_code=303)


@router.get("/drafts/{ident}/retraction-status")
async def retraction_status_route(request: Request, ident: str) -> Response:
    """Read-only retraction state of everything this draft cites — the
    same no-network read the export
    preflight uses (``draft_retraction_report(check=False)``). Backs the
    export pane's passive "N of M cited papers have never been checked"
    warning: the pane fetches this on load, so the warning is visible
    before the user ever presses "check retractions"."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    # Off the event loop — the page fires this on load (x-init), and the
    # walk is seconds on a big draft; run inline it starved every other
    # request, including the export job's /export/start (gr493192).
    report = await asyncio.to_thread(_safe_retraction_report, store, ref)
    if report is None:
        return JSONResponse(
            {"ok": False, "error": "retraction status unavailable"}, status_code=502
        )
    return JSONResponse(_retraction_report_json(report))


@router.post("/drafts/{ident}/retraction-check")
async def retraction_check_route(request: Request, ident: str) -> Response:
    """Retraction-watch button — trigger 2 of the demand-driven retraction
    model (trigger 1: ``precis.taproot.hub.attach_evidence``). Re-checks
    the draft's cited papers via Crossref (TTL-gated); ``force=1``
    bypasses the TTL, else a same-day re-press is a silent no-op.

    Same press validates DOIs (gr690484):
    ``draft_retraction_report`` reuses the retraction check's own Crossref
    round-trip for DOI-validity where that check already hit the network,
    falling back to ``check_refs_doi_validity`` only for TTL-fresh cites
    it skipped — never two GETs for the same DOI. One wait refreshes both
    signals; a never-validated DOI comes back stamped ``valid``/``not_found``.

    Per-press cap, not a horizon: checks at most ``_RETRACTION_CHECK_CAP``
    cites (``select_for_check``: never-checked first, then oldest stamp);
    repeat presses continue through the draft. The *report* covers every
    cite regardless — the "N of M never checked" prompt reads off it, and
    scoping to the checked subset would make a half-walked draft look
    complete.

    Whole walk (body render included) runs in one worker thread under
    ``_RETRACTION_CHECK_BUDGET_S`` — a slow Crossref or big draft can't
    pin the event loop or the request."""
    from precis.export.retraction import (
        cited_paper_refs,
        draft_retraction_report,
        select_for_check,
    )

    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    form = await request.form()
    scope = str(form.get("retraction_check") or "stale")
    if scope not in {"none", "stale", "all"}:
        return JSONResponse({"error": "invalid retraction_check"}, status_code=400)
    force = scope == "all" or str(form.get("force") or "") in ("1", "true", "yes", "on")

    def _run() -> tuple[Any, list[str], int, int]:
        # ``cited_paper_refs`` renders the draft body to learn what it
        # cites — seconds on a big draft. It belongs in here, inside the
        # budget, not on the event loop ahead of it.
        upgrades: list[int] = []
        refs, unresolved = cited_paper_refs(store, ref, upgrades=upgrades)
        selected = select_for_check(refs, _RETRACTION_CHECK_CAP)
        report = draft_retraction_report(
            store,
            ref,
            cited_slugs=[r.slug for r in refs],
            check_slugs=[r.slug for r in selected],
            upgrade_targets=upgrades,
            check=scope != "none",
            force=force,
            mailto=_crossref_mailto(),
        )
        return report, unresolved, len(refs), len(selected) if scope != "none" else 0

    try:
        report, unresolved, total, checked_now = await asyncio.wait_for(
            asyncio.to_thread(_run), timeout=_RETRACTION_CHECK_BUDGET_S
        )
    except TimeoutError:
        # asyncio.wait_for cancels our await, but the underlying thread
        # keeps running to completion in the background — it just finishes
        # unobserved, stamping as it goes. What matters here is that this
        # request (and the event loop) doesn't wait on it. Because
        # selection is by need, whatever it stamped is progress a later
        # press builds on rather than repeats.
        log.warning(
            "drafts: retraction-check exceeded its %.0fs budget for %s "
            "(walk continues in the background)",
            _RETRACTION_CHECK_BUDGET_S,
            ident,
        )
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    f"the retraction walk ran past its "
                    f"{_RETRACTION_CHECK_BUDGET_S:.0f}s budget — whatever it "
                    "checked before the cutoff is saved; press again to pick up "
                    "where it left off"
                ),
            },
            status_code=504,
        )
    except Exception:  # pragma: no cover - defensive, see _safe_retraction_report
        log.error("drafts: retraction-check failed for %s", ident, exc_info=True)
        return JSONResponse(
            {"ok": False, "error": "retraction check failed — see server log"},
            status_code=502,
        )

    truncated = scope != "none" and checked_now < total
    payload = _retraction_report_json(report)
    payload["unresolved"] = unresolved
    payload["truncated"] = truncated
    payload["checked_now"] = checked_now
    if truncated:
        payload["truncated_total"] = total
        payload["summary"] = (
            f"re-checked {checked_now} of {total} cited papers this press "
            f"(per-press cap) — press again to continue. {report.summary()}"
        )
    return JSONResponse(payload)


def _citations_page(
    request: Request,
    ident: str,
    table: Any,
    only: str | None,
    *,
    message: str = "",
    status_code: int = 200,
) -> Response:
    """Render ``smartdraft/citations.html.j2`` for one built table."""
    from precis.export.citation_table import CHECK_CAP, FILTERS

    return templates.TemplateResponse(
        request,
        "smartdraft/citations.html.j2",
        {
            "ident": ident,
            "rows": table.filtered(only),
            "counts": table.counts(),
            "unresolved": table.unresolved,
            "only": only,
            "filters": FILTERS,
            "check_cap": CHECK_CAP,
            "message": message,
        },
        status_code=status_code,
    )


@router.get("/drafts/{ident}/citations")
async def citations_page(request: Request, ident: str) -> Response:
    """The draft citation table (gr725269): one row per cited paper,
    problems first, with full text, retraction state and the citing blocks.
    ``?only=unchecked|retracted|missing`` filters. A read; the walk renders
    the body once, so it runs off the event loop."""
    from precis.export.citation_table import FILTERS, build_citation_table

    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"error": "draft not found"}, status_code=404)
    only = request.query_params.get("only") or None
    if only not in (None, *FILTERS):
        only = None
    table = await asyncio.to_thread(build_citation_table, store, ref)
    return _citations_page(request, ident, table, only)


@router.post("/drafts/{ident}/citations/check")
async def citations_check(request: Request, ident: str) -> Response:
    """The citation table's **check now**: ``ref_id`` re-checks one paper
    past the TTL; without it the unchecked papers are checked, at most
    ``CHECK_CAP`` per press. Same budget as the export pane's button."""
    from precis.export.citation_table import FILTERS, check_citations

    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"error": "draft not found"}, status_code=404)
    form = await request.form()
    raw_id = str(form.get("ref_id") or "").strip()
    if raw_id and not raw_id.isdigit():
        return JSONResponse({"error": "invalid ref_id"}, status_code=400)
    only = str(form.get("only") or "") or None
    if only not in (None, *FILTERS):
        only = None
    ref_ids = [int(raw_id)] if raw_id else None
    try:
        table, n = await asyncio.wait_for(
            asyncio.to_thread(
                check_citations,
                store,
                ref,
                ref_ids=ref_ids,
                mailto=_crossref_mailto(),
            ),
            timeout=_RETRACTION_CHECK_BUDGET_S,
        )
    except TimeoutError:
        from precis.export.citation_table import build_citation_table

        table = await asyncio.to_thread(build_citation_table, store, ref)
        return _citations_page(
            request,
            ident,
            table,
            only,
            message=(
                f"The check ran past its {_RETRACTION_CHECK_BUDGET_S:.0f}s budget. "
                "What it checked is saved; press again to continue."
            ),
            status_code=504,
        )
    return _citations_page(
        request, ident, table, only, message=f"Checked {n} paper(s)."
    )


@router.post("/drafts/{ident}/doi-fetch")
async def doi_fetch_route(request: Request, ident: str) -> Response:
    """ "Fetch missing DOIs" button (gr690484 phase 2) — the fix action
    beside the retraction button. Resolves the draft's *fetchable* cites
    (no DOI, but an arxiv/pubmed/s2 id) by identifier or title+author and
    writes the DOI back onto the ref (``precis.ingest.doi_fetch``).

    Same budget model as ``retraction_check_route``: at most
    ``_RETRACTION_CHECK_CAP`` targets per press, picked by
    ``select_for_check``, under ``_RETRACTION_CHECK_BUDGET_S``; the
    returned report is a stored-state read over *every* cite, so a cite
    with no identifier at all stays flagged. ``force=1`` bypasses the
    per-ref attempt TTL."""
    from precis.export.retraction import (
        cited_paper_refs,
        draft_retraction_report,
        identifier_kind_for,
        select_for_check,
    )
    from precis.ingest.doi_fetch import doi_fetch_need_key, fetch_missing_dois

    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    form = await request.form()
    force = str(form.get("force") or "") in ("1", "true", "yes", "on")

    def _run() -> tuple[Any, list[str], list[Any], int]:
        upgrades: list[int] = []
        refs, unresolved = cited_paper_refs(store, ref, upgrades=upgrades)
        ids = store.identifiers_for_refs([r.id for r in refs]) if refs else {}
        targets = [
            r
            for r in refs
            if not ids.get(r.id, {}).get("doi")
            and identifier_kind_for(ids.get(r.id, {})) is not None
        ]
        selected = select_for_check(
            targets, _RETRACTION_CHECK_CAP, need_key=doi_fetch_need_key
        )
        checks = fetch_missing_dois(
            store, [r.id for r in selected], force=force, mailto=_crossref_mailto()
        )
        report = draft_retraction_report(
            store,
            ref,
            cited_slugs=[r.slug for r in refs],
            upgrade_targets=upgrades,
            check=False,
        )
        return report, unresolved, checks, len(targets)

    try:
        report, unresolved, checks, n_targets = await asyncio.wait_for(
            asyncio.to_thread(_run), timeout=_RETRACTION_CHECK_BUDGET_S
        )
    except TimeoutError:
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    f"the DOI fetch ran past its {_RETRACTION_CHECK_BUDGET_S:.0f}s "
                    "budget — resolved DOIs are saved; press again to continue"
                ),
            },
            status_code=504,
        )
    except Exception:  # pragma: no cover - defensive
        log.error("drafts: doi-fetch failed for %s", ident, exc_info=True)
        return JSONResponse(
            {"ok": False, "error": "DOI fetch failed — see server log"},
            status_code=502,
        )

    payload = _retraction_report_json(report)
    payload["unresolved"] = unresolved
    payload["doi_fetch"] = {
        "targets": n_targets,
        "attempted": sum(
            c.outcome in ("resolved", "unresolved", "unchecked") for c in checks
        ),
        "resolved": [
            {"ref_id": c.ref_id, "doi": c.doi, "source": c.source}
            for c in checks
            if c.outcome == "resolved"
        ],
        "unresolved": [
            {"ref_id": c.ref_id, "note": c.note, "error": c.error}
            for c in checks
            if c.outcome in ("unresolved", "unchecked")
        ],
    }
    return JSONResponse(payload)


@router.post("/drafts/{ident}/remarkable")
async def send_remarkable_route(request: Request, ident: str) -> Response:
    """Start a ``remarkable_send`` job — export the draft in reMarkable mode
    (RM2 geometry + citations as self-contained footnotes), compile the PDF,
    and upload it to the tablet. Runs on a worker; progress + result land
    under the draft's project on the todo page. Redirects back to the reader.

    Only meaningful when the signed-in user has paired their own reMarkable
    device — the button is hidden otherwise, but we re-check here so a stale
    page can't enqueue a job that would just fail. The credential is
    per-user only (no signed-in user ⇒ no credential): the login is threaded
    into the job so it resolves *their* paired device (see
    ``precis.export.remarkable``)."""
    from precis.export.remarkable import remarkable_configured

    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)
    user = current_user(request)
    login = user.login if user is not None else None
    if not remarkable_configured(store, login=login):
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "title": "reMarkable not configured",
                "detail": "no reMarkable device is paired for your account "
                "— pair your tablet at /account.",
                "status": 400,
            },
            status_code=400,
        )
    slug = str(ref.slug or ref.id)
    params: dict[str, Any] = {"draft": slug}
    if login:
        params["user"] = login
    form = await request.form()
    if str(form.get("placeholder_figures") or "") in {"1", "true", "on"}:
        params["placeholder_figures"] = True
    return await redirect_or_error(
        request,
        "put",
        {
            "kind": "job",
            "job_type": "remarkable_send",
            "parent_id": _job_parent(store, ref),
            "params": params,
            # Login-scoped: two users sending the same draft target
            # different tablets, so they must not coalesce into one job.
            "idem_key": f"remarkable_send:{slug}:{login or 'shared'}",
        },
        redirect=f"/drafts/{ident}",
        error_title="reMarkable send error",
    )


@router.post("/drafts/{ident}/remarkable-papers")
async def send_remarkable_papers_route(request: Request, ident: str) -> Response:
    """Start a ``remarkable_papers_send`` job — send every cited source PDF
    (papers/patents/datasheets) of the draft to the tablet. No export/compile
    is involved: the sources are already-ingested PDFs, pushed as-is into a
    per-draft folder. Runs on a worker; progress + result land under the
    draft's project on the todo page. Redirects back to the reader.

    Only meaningful when the signed-in user has paired their own reMarkable
    device — the button is hidden otherwise, but we re-check here so a stale
    page can't enqueue a job that would just fail. The credential is
    per-user only (no signed-in user ⇒ no credential): the login is threaded
    into the job so it resolves *their* paired device (see
    ``precis.export.remarkable``)."""
    from precis.export.remarkable import remarkable_configured

    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)
    user = current_user(request)
    login = user.login if user is not None else None
    if not remarkable_configured(store, login=login):
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "title": "reMarkable not configured",
                "detail": "no reMarkable device is paired for your account "
                "— pair your tablet at /account.",
                "status": 400,
            },
            status_code=400,
        )
    slug = str(ref.slug or ref.id)
    params: dict[str, Any] = {"draft": slug}
    if login:
        params["user"] = login
    return await redirect_or_error(
        request,
        "put",
        {
            "kind": "job",
            "job_type": "remarkable_papers_send",
            "parent_id": _job_parent(store, ref),
            "params": params,
            # Login-scoped: two users sending the same draft target
            # different tablets, so they must not coalesce into one job.
            "idem_key": f"remarkable_papers_send:{slug}:{login or 'shared'}",
        },
        redirect=f"/drafts/{ident}",
        error_title="reMarkable send error",
    )


@router.post("/drafts/{ident}/remarkable-reading")
async def send_remarkable_reading_route(request: Request, ident: str) -> Response:
    """Start a ``remarkable_reading_send`` job — typeset each cited source
    (papers/patents/datasheets) of the draft as a tablet-sized "reading
    edition" (body chunks + a claims appendix + the original PDF when this
    host holds a copy) and send each to the tablet. Runs on a worker;
    progress + result land under the draft's project on the todo page.
    Redirects back to the reader.

    Only meaningful when the signed-in user has paired their own reMarkable
    device — the button is hidden otherwise, but we re-check here so a stale
    page can't enqueue a job that would just fail. The credential is
    per-user only (no signed-in user ⇒ no credential): the login is threaded
    into the job so it resolves *their* paired device (see
    ``precis.export.remarkable``)."""
    from precis.export.remarkable import remarkable_configured

    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)
    user = current_user(request)
    login = user.login if user is not None else None
    if not remarkable_configured(store, login=login):
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "title": "reMarkable not configured",
                "detail": "no reMarkable device is paired for your account "
                "— pair your tablet at /account.",
                "status": 400,
            },
            status_code=400,
        )
    slug = str(ref.slug or ref.id)
    params: dict[str, Any] = {"draft": slug}
    if login:
        params["user"] = login
    return await redirect_or_error(
        request,
        "put",
        {
            "kind": "job",
            "job_type": "remarkable_reading_send",
            "parent_id": _job_parent(store, ref),
            "params": params,
            # Login-scoped: two users sending the same draft target
            # different tablets, so they must not coalesce into one job.
            "idem_key": f"remarkable_reading_send:{slug}:{login or 'shared'}",
        },
        redirect=f"/drafts/{ident}",
        error_title="reMarkable send error",
    )


def _delete_confirm_ok(ref: Any, confirm: str) -> bool:
    """The type-the-name guard: the typed text must match the draft's title
    or slug (trimmed, case-insensitive). Deliberately strict — a delete must
    be intentional, not a stray click."""
    typed = confirm.strip().casefold()
    if not typed:
        return False
    candidates = [
        str(ref.title or "").strip().casefold(),
        str(ref.slug or "").strip().casefold(),
    ]
    return typed in [c for c in candidates if c]


@router.post("/drafts/{ident}/delete")
async def delete_draft(
    request: Request, ident: str, confirm: str = Form("")
) -> Response:
    """Soft-delete a whole draft, gated on typing its name. Atomic
    (``store.drafts.retire_draft`` marks the ref deleted + retires its chunks
    in one transaction); recoverable. The owning project todo is left
    intact — this deletes the document, not the project."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)
    if not _delete_confirm_ok(ref, confirm):
        # name mismatch — bounce back to the reader, nothing deleted.
        return RedirectResponse(url=f"/drafts/{ident}", status_code=303)
    # Ref-level ``delete`` verb: the same atomic retire_draft, plus the
    # machine-owned-body refusal (gr343752).
    body, is_error = await await_dispatch(
        request,
        "delete",
        {
            "kind": "draft",
            "id": ref.slug or str(ref.id),
            "confirm": f"delete-draft-{ref.slug or ref.id}",
        },
    )
    if is_error:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "active_tab": "drafts",
                "title": "Delete draft error",
                "status": 400,
                "detail": body,
            },
            status_code=400,
        )
    return RedirectResponse(url="/drafts", status_code=303)


@router.get("/draft/{ident}")
async def reader_alias(request: Request, ident: str) -> RedirectResponse:
    """Singular ``/draft/<id>`` → the smartdraft reader (the sole draft reader
    since the classic reader was retired)."""
    url = f"/smartdraft/{ident}"
    if request.url.query:
        url += f"?{request.url.query}"
    return RedirectResponse(url=url, status_code=307)


@router.get("/drafts/{ident}")
async def reader(request: Request, ident: str) -> RedirectResponse:
    """The classic virtual-scroll reader is retired — ``/smartdraft/{ident}`` is
    the sole draft reader now. Kept as a 307 redirect so every bookmark, quest
    link, and ``/c/<handle>`` deep-link still lands on the draft. The query is
    forwarded explicitly — a ``?focus=<dc>`` the figure-post routes append
    names smartdraft's anchor, and a bare 307 does NOT carry it (gr693825)."""
    url = f"/smartdraft/{ident}"
    if request.url.query:
        url += f"?{request.url.query}"
    return RedirectResponse(url=url, status_code=307)


def _draft_version(store: Store, ref_id: int) -> int:
    """Monotone version token = max ``chunk_events.event_id`` over the
    draft's chunks. Bumps on every chunk create/edit/move/retire, so it
    doubles as the cache key for a compiled PDF."""
    with store.pool.connection() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(ce.event_id), 0) FROM chunk_events ce "
            "JOIN chunks c ON c.chunk_id = ce.chunk_id WHERE c.ref_id = %s",
            (ref_id,),
        ).fetchone()
    return int(row[0]) if row else 0


# `Any`, not `Store`: test_pdf_cache_token_includes_ref_updated_at calls
# this with a bare `None` — `_draft_version` is monkeypatched away in that
# test, so the sentinel never reaches a real `store.pool` access
# (precedent: `briefing_cast._lane_quest`).
def _pdf_cache_token(store: Any, ref: Any) -> str:
    """Cache key for a compiled PDF — the chunk-level ``_draft_version``
    token *plus* the ref's ``updated_at`` epoch.

    ``_draft_version`` only counts ``chunk_events``, so it misses ref-level
    metadata the export actually renders — the author byline, title, year —
    because editing those columns emits no chunk event. Without the
    ``updated_at`` component, setting the author via the Authors panel left
    the token unchanged and the stale pre-edit PDF (with the ``meta.author``
    / ``precis`` fallback byline) was served from cache. ``mark_viewed``
    touches only ``last_viewed_at`` (not ``updated_at``), so a plain page
    view does not bump this token and force a needless recompile."""
    version = _draft_version(store, ref.id)
    updated = getattr(ref, "updated_at", None)
    rev = int(updated.timestamp()) if updated is not None else 0
    return f"{version}.{rev}"


def _export_stamp() -> str:
    """UTC stamp for export download names (``YYYYMMDD-HHMMZ``): one draft
    exported twice in a day must not overwrite itself in the Downloads
    folder, and the stamp says which copy a reviewer is holding."""
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y%m%d-%H%MZ")


def _links_wanted(request: Request) -> bool:
    """``?links=0`` turns off the inline ``doi`` / library-search hyperlink
    runs after each cite mark (both exporters); anything else keeps them."""
    return request.query_params.get("links") not in ("0", "false", "no")


def _claims_wanted(request: Request) -> bool:
    """``?claims=0`` omits the "Published claim artifacts" appendix (both
    exporters); anything else keeps it."""
    return request.query_params.get("claims") not in ("0", "false", "no")


async def _audience_blocked_response(
    request: Request, store: Any, ref: Any, audience: str
) -> Response | None:
    """Apply the audience guard before rendering or serving a cached PDF."""
    from precis.export.audience import guard_audience

    try:
        await asyncio.to_thread(guard_audience, store, ref, audience)
    except BadInput as exc:
        return _export_input_blocked_response(request, exc)
    return None


def _export_input_blocked_response(request: Request, exc: BadInput) -> Response:
    """Keep late supplement validation refusals as actionable export errors."""
    return templates.TemplateResponse(
        request,
        "error.html.j2",
        {
            "active_tab": "drafts",
            "title": "Export blocked",
            "status": 422,
            "detail": str(exc),
        },
        status_code=422,
    )


def _bundle_supplement(
    target: Path,
    supplement: Path,
    *,
    report: Path | None = None,
    report_name: str | None = None,
) -> None:
    """Deliver one supplement ZIP beside the document, including source bundles."""
    from zipfile import ZIP_DEFLATED, ZipFile

    with ZipFile(target, "w" if report is not None else "a", ZIP_DEFLATED) as bundle:
        if report is not None:
            bundle.write(report, report_name or report.name)
        bundle.write(supplement, "supplement.zip")


def _pdf_cache_dir(
    ref_id: int,
    version: int | str,
    *,
    sources: bool = False,
    withheld: frozenset[str] = frozenset(),
    links: bool = True,
    claims: bool = True,
    audience: str = "dev",
    base_url: str = "",
) -> Path:
    """Per-(draft, version) build dir for the compiled PDF. Lives under
    the system temp so it survives within a deploy and is cheap to
    discard; a new version compiles into a fresh dir, so a stale PDF is
    never served. ``version`` is the composite token from
    :func:`_pdf_cache_token` (chunk version + ref ``updated_at``).

    ``sources=True`` uses a distinct ``<version>-src`` dir so the
    self-contained (pdfpages-appendix) PDF caches separately from the plain
    one — both variants can coexist for the same version.

    ``withheld`` (the figures rendered as withheld boxes under
    ``placeholder_figures``) adds a ``-wh<digest>`` segment: a PDF compiled
    with boxes must not be served once the permissions are granted, and the
    grant may not bump the version token.

    ``links=False`` (the ``?links=0`` submission copy, no inline doi /
    library runs) adds ``-nolinks`` so the two variants cache apart.
    The record-link revision invalidates builds from before audience support;
    builds also include a digest of the configured URL, so moving the web
    application updates both collaborator links and the external host guard."""
    import hashlib
    import tempfile

    tag = f"{version}-src" if sources else str(version)
    if withheld:
        digest = hashlib.sha1(",".join(sorted(withheld)).encode("utf-8")).hexdigest()
        tag = f"{tag}-wh{digest[:8]}"
    tag = f"{tag}-records-v2"
    digest = hashlib.sha256(base_url.encode("utf-8")).hexdigest()
    tag = f"{tag}-web{digest[:12]}"
    if not links:
        tag = f"{tag}-nolinks"
    if not claims:
        tag = f"{tag}-noclaims"
    if audience == "external":
        tag = f"{tag}-external"
    return Path(tempfile.gettempdir()) / "precis-draft-pdf" / str(ref_id) / tag


@router.get("/drafts/{ident}/pdf")
async def pdf(request: Request, ident: str) -> Response:
    """Compile the draft to PDF on demand and serve it, cached by the
    draft's version token for dev exports. External exports always use a
    fresh build directory: changes to supplement dependencies need not bump
    the draft version or the referenced record's timestamp.

    Degrades cleanly: with no ``latexmk`` on the host (``--pdf`` is a
    no-op in such builds) it returns a friendly 503 rather than a 500;
    on a LaTeX error it returns the compile log tail so the failure is
    debuggable (and feeds the future LLM-repair loop)."""
    from precis.export.compile import compile_pdf, have_latexmk
    from precis.export.latex import export_draft

    # Same reuse as the .docx route: the job's per-export memoised store
    # (``export_store``) carries the preflight's warm lookups into the
    # render; a direct GET gets the plain store.
    store = request.scope.get("export_store") or get_store(request)
    ref = request.scope.get("export_ref") or _draft_ref(store, ident)
    if ref is None:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "active_tab": "drafts",
                "title": "Draft not found",
                "status": 404,
                "detail": f"no draft {ident!r}",
            },
            status_code=404,
        )

    audience = request.query_params.get("audience", "dev")
    blocked = await _audience_blocked_response(request, store, ref, audience)
    if blocked is not None:
        return blocked

    # Draft-level export gate — the same shared preflight the ``.docx`` and
    # PDF-job routes run, applied here too so the most-pressed export control
    # (the "download PDF" link) can't ship what the others refuse. Gate before
    # the version cache so a figure permission lapse or new notice is visible.
    ignore_retractions = _flag(request, "ignore_retractions")
    placeholder_figures = _flag(request, "placeholder_figures")
    # Same reason as the .docx route: keep the gate walks off the loop —
    # and reuse the job's stage-1 verdict when it ran there.
    pf: Any = request.scope.get("export_preflight")
    if pf is None:
        pf = await asyncio.to_thread(
            draft_export_preflight,
            store,
            ref,
            ignore_retractions=ignore_retractions,
            placeholder_figures=placeholder_figures,
        )
    if pf.figures_blocked:
        return _figure_clearance_blocked_response(
            request, pf.figures_blocked, pf.clearance_total
        )
    if pf.retraction_override:
        log.warning(
            "drafts: export override — draft=%s (%s) retracted cites=%s",
            ref.id,
            ref.slug,
            [p.slug for p in pf.retraction_override],
        )

    with_sources = request.query_params.get("sources") in ("1", "true", "yes")
    links = _links_wanted(request)
    claims = _claims_wanted(request)
    from precis.export.audience import web_base_url

    report = getattr(pf, "retraction_report", None)
    ephemeral = request.scope.get("retraction_report") is not None or bool(
        report and (report.retracted or report.soft)
    )
    if audience == "external" or ephemeral:
        cache_dir = Path(tempfile.mkdtemp(prefix="precis-draft-external-"))
    else:
        base_url = await asyncio.to_thread(web_base_url, store)
        cache_dir = _pdf_cache_dir(
            ref.id,
            _pdf_cache_token(store, ref),
            sources=with_sources,
            withheld=pf.withheld_handles,
            links=links,
            claims=claims,
            audience=audience,
            base_url=base_url,
        )
    handed_off = False
    try:
        pdf_path = cache_dir / "main.pdf"
        suffix = "-with-sources" if with_sources else ""
        # A cast draft downloads as its human stem (``morning_brief_<date>.pdf``),
        # matching the mp3 on the feed; other drafts keep their slug plus a UTC
        # stamp so successive exports stay distinguishable.
        from precis.reading.cast_common import export_basename_for_meta

        base = export_basename_for_meta(getattr(ref, "meta", None)) or (
            f"{ref.slug or ref.id}-{_export_stamp()}"
        )
        filename = f"{base}{suffix}.pdf"

        if audience == "external" or ephemeral or not pdf_path.exists():
            if not have_latexmk():
                return templates.TemplateResponse(
                    request,
                    "error.html.j2",
                    {
                        "active_tab": "drafts",
                        "title": "PDF unavailable",
                        "status": 503,
                        "detail": (
                            "latexmk is not installed on this host, so the draft "
                            "can't be compiled to PDF here. Run `precis draft export "
                            f"{ref.slug or ref.id} --pdf` on a host with a TeX "
                            "toolchain, or install mactex/TeX Live on the web host."
                        ),
                    },
                    status_code=503,
                )
            progress.report("exporting LaTeX project")
            # Off the event loop, like the gate walks above — the LaTeX build
            # plus a latexmk pass is minutes, not milliseconds.
            try:
                await asyncio.to_thread(
                    export_draft,
                    store,
                    ref,
                    target_dir=cache_dir,
                    retraction_report=request.scope.get("retraction_report"),
                    retraction_check=request.scope.get("retraction_check", "none"),
                    include_sources=with_sources,
                    withheld_figures=pf.withheld_handles,
                    doi_links=links,
                    library_links=links,
                    claim_appendix=claims,
                    record_lint=False,
                    audience=audience,
                )
            except BadInput as exc:
                return _export_input_blocked_response(request, exc)
            progress.report("compiling PDF (latexmk)")
            result = await asyncio.to_thread(compile_pdf, cache_dir)
            if not result.ok:
                return templates.TemplateResponse(
                    request,
                    "error.html.j2",
                    {
                        "active_tab": "drafts",
                        "title": "PDF compile failed",
                        "status": 500,
                        "detail": (
                            "latexmk could not build this draft. Last lines of "
                            f"the log:\n\n{result.log_tail}"
                        ),
                    },
                    status_code=500,
                )
        if audience == "external":
            zip_path = cache_dir / "external-bundle.zip"
            await asyncio.to_thread(
                _bundle_supplement,
                zip_path,
                cache_dir / "supplement.zip",
                report=pdf_path,
                report_name=filename,
            )
            response = FileResponse(
                zip_path,
                media_type="application/zip",
                filename=f"{base}{suffix}-bundle.zip",
                background=BackgroundTask(shutil.rmtree, cache_dir, ignore_errors=True),
            )
            # Background jobs retain this response without sending it; their
            # download route creates a fresh response and TTL expiry cleans up.
            handed_off = True
            return response
        handed_off = True
        return FileResponse(
            pdf_path,
            media_type="application/pdf",
            filename=filename,
            background=BackgroundTask(shutil.rmtree, cache_dir, ignore_errors=True)
            if ephemeral
            else None,
        )
    finally:
        if (audience == "external" or ephemeral) and not handed_off:
            shutil.rmtree(cache_dir, ignore_errors=True)


@router.post("/drafts/{ident}/export/start")
async def export_start_route(request: Request, ident: str) -> Response:
    """Start a background ``.docx`` / PDF build and return its job token.

    The request itself does **no** draft work — not even the draft lookup
    (gr493192): the token comes straight back so the page's "starting…"
    state isn't gated on the store. The job's reported stage 1 is the
    preflight (draft resolution + the export gates, ``resolve=`` /
    ``preflight=``), then the handler builds — all inside the job thread,
    reporting progress the status route serves. A missing draft ends the
    job as ``error: draft not found`` (the bar shows it: a 200 + error
    status, where the start route used to return a 404).

    ``?fmt=docx|pdf`` plus the same query the direct download takes
    (``sources``, ``citations``, overrides…). The page polls
    :func:`export_status_route`, then fetches the file from
    :func:`export_download_route`. See :mod:`precis_web.export_jobs`."""
    from functools import partial
    from urllib.parse import parse_qsl

    from precis_web import export_jobs

    pairs = parse_qsl(request.url.query, keep_blank_values=True)
    fmt = next((v for k, v in pairs if k == "fmt"), "docx")
    handler = {
        "docx": export_docx_route,
        "pdf": pdf,
        "zip": papers_zip_route,
    }.get(fmt)
    if handler is None:
        return JSONResponse(
            {"ok": False, "error": f"unknown fmt {fmt!r}"}, status_code=400
        )
    query = urlencode([(k, v) for k, v in pairs if k != "fmt"]).encode("latin-1")
    job = export_jobs.start(
        request,
        ident,
        fmt,
        handler,
        query,
        resolve=_draft_ref,
        # The papers bundle isn't an export document — the docx/PDF gates
        # (retraction, figure clearance) don't apply to it.
        preflight=None
        if fmt == "zip"
        else partial(_export_preflight, check_retractions=fmt == "pdf"),
    )
    return JSONResponse(
        {
            "ok": True,
            "token": job.token,
            "fallback": f"{_async_url(ident, fmt)}{'?' + query.decode('latin-1') if query else ''}",
        }
    )


def _async_url(ident: str, fmt: str) -> str:
    return (
        f"/drafts/{ident}/"
        + {"docx": "export.docx", "pdf": "pdf", "zip": "papers.zip"}[fmt]
    )


def _export_preflight(
    store: Store, ref: Any, request: Request, *, check_retractions: bool = False
) -> Any:
    """The shared export gates, run as the async job's reported stage 1
    (``export_jobs.start``): the same ``draft_export_preflight`` the
    handlers run for a direct GET, with the override flags parsed off the
    fabricated GET's query. PDF downloads refresh the requested scope
    before gating; Word uses stored state only."""
    report = None
    if check_retractions:
        from precis.export import progress
        from precis.export.retraction import draft_retraction_report

        scope = request.query_params.get("retraction_check", "stale")
        if scope not in {"none", "stale", "all"}:
            raise ValueError("invalid retraction_check: choose none, stale or all")
        progress.report("checking retractions")
        report = draft_retraction_report(
            store,
            ref,
            check=scope != "none",
            force=scope == "all",
            mailto=_crossref_mailto(),
        )
        progress.report(report.coverage_summary())
        request.scope["retraction_report"] = report
        request.scope["retraction_check"] = scope
    return draft_export_preflight(
        store,
        ref,
        ignore_retractions=_flag(request, "ignore_retractions"),
        placeholder_figures=_flag(request, "placeholder_figures"),
        retraction_report=report,
    )


@router.get("/drafts/{ident}/export/status/{token}")
async def export_status_route(request: Request, ident: str, token: str) -> Response:
    """Progress of a background export: ``state`` (running / done / blocked /
    error), ``stage``, ``done`` / ``total`` / ``pct`` where countable."""
    from precis_web import export_jobs

    job = export_jobs.get(token, ident)
    if job is None:
        return JSONResponse(
            {"state": "error", "error": "unknown or expired export"}, status_code=404
        )
    return JSONResponse(job.snapshot())


@router.get("/drafts/{ident}/export/download/{token}")
async def export_download_route(request: Request, ident: str, token: str) -> Response:
    """Serve the finished background export (the same file the direct
    route would have streamed)."""
    from precis_web import export_jobs

    job = export_jobs.get(token, ident)
    if job is None or job.response is None:
        return RedirectResponse(url=f"/drafts/{ident}", status_code=303)
    r = job.response
    if isinstance(r, FileResponse):
        return FileResponse(r.path, filename=r.filename, media_type=r.media_type)
    # A gated/blocked export stored the gate page the job already rendered —
    # serve it rather than sending the client through the synchronous route
    # (which would re-run the whole preflight, gr493192).
    if job.state == "blocked":
        return r
    return RedirectResponse(url=f"/drafts/{ident}", status_code=303)


_RENDER_LOCKS: dict[int, threading.Lock] = {}
_RENDER_LOCKS_GUARD = threading.Lock()


def _render_pending_blob(store: Store, handle: str) -> str | None:
    """Render a ``render_pending`` figure, single-flight per chunk: concurrent
    viewers queue on one lock and, once through, re-read the chunk — the
    first render has refreshed the chunk, so they skip straight to the blob."""
    from precis.render.figure import ensure_rendered, needs_render

    chunk = store.drafts.get_draft_chunk(handle)
    if chunk is None or not needs_render(store, chunk):
        return None
    with _RENDER_LOCKS_GUARD:
        lock = _RENDER_LOCKS.setdefault(chunk.chunk_id, threading.Lock())
    with lock:
        fresh = store.drafts.get_draft_chunk(handle)  # re-check under the lock
        if fresh is None:
            return None
        return ensure_rendered(store, fresh)


@router.get("/drafts/blob/{handle}")
async def chunk_blob(request: Request, handle: str) -> Response:
    """Raw bytes for a figure chunk's image — the ``<img>``
    ``src`` the reader points at. 404 when the chunk carries no blob. The
    handle is globally unique, so no draft ident is needed."""
    store = get_store(request)
    headers = {"Cache-Control": "public, max-age=300"}
    # A pending or stale graph figure renders on view (sandboxed — off the event
    # loop). A failure serves the placeholder uncached, flagged in a header,
    # so the next view retries.
    from starlette.concurrency import run_in_threadpool

    err = await run_in_threadpool(_render_pending_blob, store, handle)
    if err:
        headers = {"Cache-Control": "no-store", "X-Render-Error": err[:200]}
    blob = store.drafts.get_chunk_blob(handle)
    if blob is None:
        return Response(status_code=404)
    data, mime = blob
    return Response(content=data, media_type=mime, headers=headers)


def _is_dc(handle: str) -> bool:
    """True for a universal draft-chunk handle (``dc<id>``)."""
    p = handle_registry.parse(handle)
    return bool(p and p[0] == "draft" and p[1])


def _is_profile_handle(handle: str) -> bool:
    """True for a ``pf<N>`` profile handle."""
    p = handle_registry.parse(handle)
    return bool(p and p[0] == "profile")


def _marks_view(store: Store, marks: dict[str, Any]) -> dict[str, Any]:
    """A client-friendly render of the sticky set: ``pens`` (dc handles) + an
    ``eyes`` list carrying each eye's kind/title/is-draft-chunk so the tray can
    label a promoted ring target (``pa721 — Rigidity percolation``)."""
    eyes_map: dict[str, str] = marks.get("eyes") or {}
    parsed = {h: handle_registry.parse(h) for h in eyes_map}
    ref_ids = [p[2] for p in parsed.values() if p and not p[1]]
    titles = store.fetch_refs_by_ids(ref_ids) if ref_ids else {}
    eyes: list[dict[str, Any]] = []
    for h, ext in eyes_map.items():
        p = parsed[h]
        if p and p[0] == "profile":
            continue  # owner-private, never a working-set eye (gr490266)
        is_chunk = bool(p and p[1])
        title = ""
        if p and not is_chunk:
            r = titles.get(p[2])
            title = (getattr(r, "title", None) or "") if r else ""
        eyes.append(
            {
                "handle": h,
                "extent": ext,
                "kind": p[0] if p else "?",
                "title": title,
                "dc": is_chunk,
            }
        )
    return {"pens": list(marks.get("pens") or []), "eyes": eyes}


@router.post("/drafts/{ident}/marks")
async def edit_marks(request: Request, ident: str) -> JSONResponse:
    """Toggle a pen/eye on draft chunks in the reader's sticky working set
    (hand-driven). Body ``{op:'pen'|'eye'|'clear', handles:[dc…],
    on?:bool, extent?:str}``. Penning auto-opens an eye; ``clear`` wipes. Returns
    the stored marks so the client re-syncs its glyph sets."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    op = str(payload.get("op") or "")
    # A profile has no place in a working set and is owner-private
    # (gr490266): its handle is never stored, so never titled back.
    handles = [
        str(h)
        for h in (payload.get("handles") or [])
        if str(h).strip() and not _is_profile_handle(str(h))
    ]
    on = payload.get("on")
    marks = draft_eyes.load_marks(store, ref.id)
    if op == "clear":
        marks = {"pens": [], "eyes": {}, "updated_at": None}
    elif op == "pen":
        for h in handles:
            draft_eyes.toggle_pen(marks, h, on=on)
    elif op == "eye":
        ext = payload.get("extent")
        for h in handles:
            draft_eyes.toggle_eye(marks, h, on=on, extent=ext)
    else:
        return JSONResponse({"ok": False, "error": f"bad op {op!r}"}, status_code=400)
    stored = draft_eyes.save_marks(store, ref.id, marks)
    return JSONResponse({"ok": True, "marks": _marks_view(store, stored)})


@router.post("/drafts/{ident}/around")
async def edit_around(request: Request, ident: str) -> JSONResponse:
    """*Around here*: expand the given draft chunks into eyes — the chunks plus
    their reference rings promoted to real eyes (cited papers, cross-refs, linked
    notes). Body ``{handles:[dc…]}``. Returns the stored marks."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    handles = [str(h) for h in (payload.get("handles") or []) if _is_dc(str(h))]
    marks = draft_eyes.load_marks(store, ref.id)
    draft_eyes.expand_around(store, ref.id, handles, marks)
    stored = draft_eyes.save_marks(store, ref.id, marks)
    return JSONResponse({"ok": True, "marks": _marks_view(store, stored)})


@router.post("/drafts/{ident}/human-review")
async def edit_human_review(request: Request, ident: str) -> JSONResponse:
    """✓ gutter checkbox: records human sign-off on one block (distinct
    from the automated ``POST /drafts/{ident}/review`` "review ▾" menu,
    which files a reviewer todo, not a ledger row). Body ``{dc}`` (base-58
    handle or ``dc<id>``, resolved via :func:`_chunk_handle`). Writes
    through ``edit(kind='draft', review='human')`` — never calls
    ``Store.record_review`` directly, keeping the ledger single-sourced
    with the MCP/CLI verb. Returns fresh per-checker status
    (``Store.review_status_for_chunk``) + ``rollup``
    (``Store.review_rollup_for_draft``) for the client to re-sync.

    Only *sets* the checkmark; un-review is
    ``POST /drafts/{ident}/review/retract`` (``Store.retract_review``)."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    handle = str(payload.get("dc") or payload.get("handle") or "")
    dc_handle = _chunk_handle(store, handle) if handle else None
    if dc_handle is None:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    args: dict[str, Any] = {
        "kind": "draft",
        "id": dc_handle,
        "review": "human",
        "verdict": str(payload.get("verdict") or "approved"),
    }
    body, is_error = await await_dispatch(request, "edit", args)
    if is_error:
        return JSONResponse({"ok": False, "error": body}, status_code=400)
    chunk = store.drafts.get_draft_chunk(handle)
    status = (
        store.drafts.review_status_for_chunk(chunk.chunk_id)
        if chunk is not None
        else []
    )
    return JSONResponse(
        {
            "ok": True,
            "review": _review_json(store, chunk, status),
            "rollup": _rollup_json(store, ref.id),
        }
    )


#: A repeat POST of the same request text on the same anchor inside this
#: window returns the already-minted todo instead of minting a second
#: billed plan_tick — double-click / retry protection (gr553306 REQWS2);
#: the client-side in-flight guard covers the same click, this covers the
#: retry/refresh/replay paths it can't see.
_REQUEST_DEDUP_WINDOW_S = 60

#: In-flight request mints keyed ``(draft ref_id, anchor, request_sha)`` —
#: REQWS3. The dedup lookup and the mint span an ``await`` (the ``put``
#: dispatch drops to a worker thread), so two near-simultaneous POSTs of
#: one request would each pass the dedup lookup and bill two todos. The
#: first POST registers ``{"event", "resp"}`` and holds the key until its
#: response is ready (released in ``finally``); a same-key POST arriving
#: mid-flight waits up to ``_REQUEST_INFLIGHT_WAIT_S`` on the event, then
#: returns the holder's stored response as a dedup — or, on timeout or a
#: failed holder, falls through to its own dedup lookup + mint.
_REQUEST_INFLIGHT: dict[tuple[int, str | None, str], dict[str, Any]] = {}
_REQUEST_INFLIGHT_LOCK = threading.Lock()
_REQUEST_INFLIGHT_WAIT_S = 10.0


def _request_sha(text: str) -> str:
    """sha256 of the normalised request text — what a minted change-request
    todo carries in ``meta.request_sha`` and what the dedup compares
    (REQWS3). Normalised = outer whitespace stripped, per-line trailing
    whitespace dropped, newlines unified — a replay differs only in what
    it says, not in how it was spaced."""
    import hashlib

    normalised = "\n".join(line.rstrip() for line in text.strip().splitlines())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


def _recent_request_match(
    store: Store, anchor: str, request_sha: str
) -> dict[str, Any] | None:
    """The live anchored todo on ``anchor`` minted for THIS request text
    inside the dedup window — the request a re-fired POST returns rather
    than re-mints. Match is on ``meta.request_sha`` (sha256 of the full
    normalised text, stamped at mint): comparing only the title's first
    line deduped two different requests that happened to share one
    (gr553306 REQWS3). Only an *active* request dedups — queued or
    running; a done, failed or won't-do row is a settled ask and a repeat
    mints anew. A pre-REQWS3 mint carries no sha and simply never
    matches."""
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    best: dict[str, Any] | None = None
    for row in store.drafts.anchored_todos([anchor]).get(anchor, []):
        if row.get("request_sha") != request_sha:
            continue
        if smartdraft.request_state(row) not in ("queued", "running"):
            continue
        at = row.get("created_at")
        if (
            not isinstance(at, datetime)
            or (now - at).total_seconds() > _REQUEST_DEDUP_WINDOW_S
        ):
            continue
        if best is None or at > best["created_at"]:
            best = row
    return best


def _minted_todo_id(body: str) -> int | None:
    """The ref_id inside a ``put`` create ack (``created todo td<N> …``) —
    the first td-handle names the minted ref; a parent handle may follow."""
    m = re.search(r"\btd(\d+)\b", body)
    return int(m.group(1)) if m else None


@router.post("/drafts/{ident}/request-ws")
async def request_change_ws(request: Request, ident: str) -> JSONResponse:
    """File a change request. With a hand-curated working set, the todo gets
    ``meta.working_set = {eyes, edit_hint}`` (+ ``meta.anchor`` = first pen). With
    **nothing pinned**, it falls back to anchoring on the caller's current focus
    (``anchor``) so the ask still works on the current para + its fisheye. Body
    ``{text, model, anchor?, placement?, reasoning?, temperature?}`` — the last
    three are the optional structured selection, threaded onto
    ``meta.llm_select`` alongside the ``model`` alias's ``meta.llm_tier``.
    Response carries ``note`` (gr55762's eye-cap overflow line) only when the
    curated eye set overflowed the cap on save.

    Anchor precedence: the first **pen** (the author's explicit "edit
    these" marker), then the caller's focus (``anchor`` — the block the
    request was typed on; a bare context *eye* never outranks it, gr553306),
    then draft-chunk eyes in mark order. A candidate wins only when it
    resolves to a *live chunk of this draft* — a retired/deleted/foreign
    handle is skipped (minting it would anchor the request on a block that
    isn't here). ``meta.anchor`` stores the ``dc<id>`` form — the handle
    the reader and ``anchored_todos`` key on.

    Never a silent 200: a caller-supplied anchor that resolves to nothing
    (dead or foreign) is a 422, not an unanchored todo; a dispatch failure
    surfaces its error; an unexpected raise is logged with the draft and
    block ids and answers 502.

    Response carries ``todo`` (the minted ref_id, when resolvable) and
    ``state`` so the client badges the block immediately. A repeat POST of
    the same text on the same anchor inside ``_REQUEST_DEDUP_WINDOW_S``
    returns the existing todo with ``dedup: true`` instead of minting a
    second billed one (REQWS2). The match is on ``meta.request_sha`` — a
    sha256 of the full normalised request text stamped at mint — and only
    an *active* (queued/running) request dedups; ``_REQUEST_INFLIGHT``
    covers the check-then-mint race between near-simultaneous POSTs
    (REQWS3)."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    text = str(payload.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "empty request"}, status_code=422)
    marks = draft_eyes.load_marks(store, ref.id)
    has_marks = bool(marks["pens"] or marks["eyes"])
    model = str(payload.get("model") or "big")
    tier = model if model in _PLANNER_MODELS else "big"
    focus_anchor = str(payload.get("anchor") or "").strip() or None
    candidates = [
        *marks["pens"][:1],
        *([focus_anchor] if focus_anchor else []),
        *(h for h in marks["eyes"] if _is_dc(h)),
    ]
    anchor = None
    for cand in candidates:
        chunk = store.drafts.get_draft_chunk(cand, kind="draft")
        if (
            chunk is not None
            and not getattr(chunk, "retired", False)
            and int(chunk.ref_id) == int(ref.id)
        ):
            anchor = getattr(chunk, "dc", None) or handle_registry.format_handle(
                "draft", chunk.chunk_id, chunk=True
            )
            break
        log.info(
            "request-ws %s: anchor candidate %r skipped (dead or foreign block)",
            ident,
            cand,
        )
    if anchor is None and focus_anchor is not None:
        return JSONResponse(
            {
                "ok": False,
                "error": f"anchor {focus_anchor} isn't a live block of this "
                "draft — refresh and retry",
            },
            status_code=422,
        )
    if not has_marks and not anchor:
        return JSONResponse(
            {
                "ok": False,
                "error": "nothing to work on — focus a paragraph or pin some",
            },
            status_code=422,
        )
    req_sha = _request_sha(text)
    meta: dict[str, Any] = {"llm_tier": tier, "request_sha": req_sha}
    working_set_meta: dict[str, Any] | None = None
    if has_marks:
        working_set_meta = draft_eyes.to_working_set_meta(marks)
        meta["working_set"] = working_set_meta
    if anchor:
        meta["anchor"] = anchor
    llm_select = llm_select_from_payload(
        placement=payload.get("placement"),
        reasoning=payload.get("reasoning"),
        temperature=payload.get("temperature"),
    )
    if llm_select:
        meta["llm_select"] = llm_select
    args: dict[str, Any] = {
        "kind": "todo",
        "text": text,
        "meta": meta,
        # Human-authored asks jump the default (prio=5) queue — the user is
        # actively waiting, unlike a background prio=8 mint. TodoHandler.put
        # takes ``prio`` as a direct int kwarg (unlike gripe/quest, it does
        # NOT translate a PRIO: tag on the tags= list — see
        # handlers/_prio_tag.py), so we pass the translated column value.
        "prio": PRIO_TAG_TO_INT["PRIO:high"],
    }
    # REQWS3 in-flight guard: the dedup check + mint below span an
    # ``await``, so a racing identical POST would pass the same dedup
    # lookup and mint a twin. First POST registers the slot; a same-key
    # POST arriving mid-flight waits briefly on its event, then returns
    # the holder's response as a dedup instead of billing again.
    req_key = (int(ref.id), anchor, req_sha)
    with _REQUEST_INFLIGHT_LOCK:
        slot = _REQUEST_INFLIGHT.get(req_key)
        if slot is None:
            slot = _REQUEST_INFLIGHT[req_key] = {
                "event": asyncio.Event(),
                "resp": None,
            }
            owner = True
        else:
            owner = False
    if not owner:
        try:
            await asyncio.wait_for(
                slot["event"].wait(), timeout=_REQUEST_INFLIGHT_WAIT_S
            )
        except TimeoutError:
            pass
        resp_hit = slot["resp"]
        if resp_hit is not None:
            return JSONResponse({**resp_hit, "dedup": True})
        # The holder failed or outran the wait — fall through to this
        # POST's own dedup lookup + mint; a landed mint still dedups there.
        # (Unregistered: ``owner`` stays False, so the finally below leaves
        # the original holder's slot alone.)
    try:
        if anchor is not None:
            prior = _recent_request_match(store, anchor, req_sha)
            if prior is not None:
                # Same request, same block, inside the window — return the
                # todo already minted rather than billing a second plan_tick
                # (gr553306 REQWS2). ``state`` rides along so the client can
                # badge it truthfully, not just "queued".
                resp_prior: dict[str, Any] = {
                    "ok": True,
                    "anchor": anchor,
                    "todo": prior["ref_id"],
                    "state": smartdraft.request_state(prior),
                    "dedup": True,
                }
                slot["resp"] = resp_prior
                return JSONResponse(resp_prior)
        project = _project_id(store, ref.id)
        if project is not None:
            args["parent_id"] = project
        try:
            body, is_error = await await_dispatch(request, "put", args)
        except Exception:
            log.exception("request-ws put raised for draft %s anchor %s", ident, anchor)
            return JSONResponse(
                {"ok": False, "error": "change request failed — see server log"},
                status_code=502,
            )
        if is_error:
            log.warning(
                "request-ws put refused for draft %s anchor %s: %s",
                ident,
                anchor,
                body[:300],
            )
            return JSONResponse({"ok": False, "error": body}, status_code=400)
        resp: dict[str, Any] = {"ok": True, "anchor": anchor, "state": "queued"}
        # The minted todo's id, so the client can badge the block immediately
        # (REQWS2): the create ack names it (``created todo td<N>``); a handler
        # that minted without naming it falls back to the dedup lookup.
        todo_id = _minted_todo_id(body)
        if todo_id is None and anchor is not None:
            match = _recent_request_match(store, anchor, req_sha)
            todo_id = match["ref_id"] if match else None
        if todo_id is not None:
            resp["todo"] = todo_id
        note = (working_set_meta or {}).get("note")
        if note:
            resp["note"] = note
        slot["resp"] = resp
        return JSONResponse(resp)
    finally:
        if owner:
            with _REQUEST_INFLIGHT_LOCK:
                if _REQUEST_INFLIGHT.get(req_key) is slot:
                    del _REQUEST_INFLIGHT[req_key]
            slot["event"].set()


@router.post("/drafts/{ident}/text")
async def edit_text_inline(
    request: Request,
    ident: str,
    handle: str = Form(...),
    text: str = Form(...),
    base_sha: str = Form(""),
) -> JSONResponse:
    """Direct (non-LLM) in-place text edit of one draft block — the inline
    editor's save (me694007, slice 2a).

    HARD-blocks (422, no write) a reference *this edit* newly breaks, so the
    editor can bounce the author back with the offending tokens ("comes back
    at you if you broke something serious"). Otherwise it writes through the
    ``edit`` verb — so link-sync + the advisory hints stay single-sourced with
    the MCP/CLI path — and returns any soft ``warnings`` (the ⚠ hint lines) for
    a non-blocking note. Optimistic concurrency via ``base_sha``: a stale token
    yields 409 so a concurrent agent edit isn't clobbered."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    chunk = store.drafts.get_draft_chunk(handle)
    if chunk is None or chunk.ref_id != ref.id:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    old_text = chunk.text or ""
    if text == old_text:  # no-op: don't churn content_sha / re-embed
        return JSONResponse({"ok": True, "warnings": [], "noop": True})
    # Hard gate: refuse to save a reference this edit newly breaks. Pre-existing
    # dead refs stay soft (see DraftHandler._newly_dangling).
    handler = get_runtime(request).hub.handler_for("draft")
    bad_chunk, bad_find = handler._newly_dangling(text, old_text)
    if bad_chunk or bad_find:
        toks = [f"[{h}]" for h in bad_chunk] + [f"finding #{s}" for s in bad_find]
        return JSONResponse(
            {
                "ok": False,
                "hard": toks,
                "error": "unresolved reference(s) introduced: "
                + ", ".join(toks)
                + " — fix or remove before saving",
            },
            status_code=422,
        )
    # Write through the edit verb (validation + link-sync + hints single-sourced).
    # The verb takes the resolved chunk's universal handle: ``dc<id>`` is
    # the canonical address it expects.
    dc = handle_registry.format_handle("draft", chunk.chunk_id, chunk=True)
    args: dict[str, Any] = {"kind": "draft", "id": dc, "text": text}
    if base_sha.strip():
        args["base_sha"] = base_sha.strip()
    body, is_error = await await_dispatch(request, "edit", args)
    if is_error:
        stale = "changed since you read" in body
        return JSONResponse(
            {"ok": False, "error": body}, status_code=409 if stale else 400
        )
    warnings = [ln.strip() for ln in body.splitlines() if ln.strip().startswith("⚠")]
    return JSONResponse({"ok": True, "warnings": warnings})


def _coerce_cell(value: Any) -> Scalar:
    """Coerce one grid-editor cell to the JSON scalar stored in ``meta.table``.

    The browser grid posts every cell as a string. Recover typed numbers —
    so they land in the ``numerics`` index and export as numbers, not quoted
    text — behind a round-trip guard: only coerce when ``str(n)`` reproduces
    the trimmed input exactly, so ``"007"`` / ``"1e3"`` / ``"1.20"`` stay
    verbatim strings rather than being silently renormalised. A blank cell is
    a genuinely empty value → ``None`` (which ``normalize_table`` accepts and
    the markdown renders as an empty cell)."""
    if not isinstance(value, str):
        return value  # client already sent a typed scalar — trust it
    s = value.strip()
    if s == "":
        return None
    try:
        if str(int(s)) == s:
            return int(s)
    except ValueError:
        pass
    try:
        if str(float(s)) == s:
            return float(s)
    except ValueError:
        pass
    return value


@router.post("/drafts/{ident}/table")
async def edit_table_inline(request: Request, ident: str) -> JSONResponse:
    """Direct (non-LLM) structured edit of a data-table chunk — the grid
    editor's save. The browser posts JSON
    ``{handle, base_sha, header:[…], rows:[[…]], caption}``; cells arrive as
    strings and are coerced back to JSON scalars (numbers stay numbers). The
    write goes through the ``edit`` verb so the strict ``normalize_table``
    gate + link-sync stay single-sourced with the MCP/CLI path — a
    ragged/empty-header table bounces 422 with the linter's own message so the
    author fixes it in place, and a stale ``base_sha`` yields 409.

    Structured-only by design: the table's markdown text is *derived*, so
    there is no free-text edit path (the inline text editor excludes tables).
    Editing a table that predates ``meta.table`` (a Marker/LaTeX import)
    through this route rewrites it into the canonical structured form."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    handle = str(payload.get("handle") or "")
    dc_handle = _chunk_handle(store, handle)
    if dc_handle is None:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    header = payload.get("header") or []
    rows_in = payload.get("rows") or []
    if not isinstance(header, list) or not isinstance(rows_in, list):
        return JSONResponse(
            {"ok": False, "error": "header and rows must be lists"}, status_code=422
        )
    rows = [
        [_coerce_cell(c) for c in row] if isinstance(row, list) else row
        for row in rows_in
    ]
    args: dict[str, Any] = {
        "kind": "draft",
        "id": dc_handle,
        "table": {"header": [str(h) for h in header], "rows": rows},
        "caption": str(payload.get("caption") or ""),
    }
    base_sha = str(payload.get("base_sha") or "").strip()
    if base_sha:
        args["base_sha"] = base_sha
    body, is_error = await await_dispatch(request, "edit", args)
    if is_error:
        stale = "changed since you read" in body
        return JSONResponse(
            {"ok": False, "error": body}, status_code=409 if stale else 422
        )
    warnings = [ln.strip() for ln in body.splitlines() if ln.strip().startswith("⚠")]
    return JSONResponse({"ok": True, "warnings": warnings})


@router.post("/drafts/{ident}/validate-refs")
async def validate_refs(
    request: Request,
    ident: str,
    text: str = Form(""),
) -> JSONResponse:
    """Live ref validation for the inline editor's squiggle (slice 2b-ii):
    return the on-screen forms of every reference in ``text`` that resolves to
    nothing, so the editor can underline them as you type. Reuses the same
    dangling-token detection as the save-time gate — the squiggle is the live
    face of the hard gate."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"dangling": []})
    handler = get_runtime(request).hub.handler_for("draft")
    chunk = handler._dangling_chunk_tokens(text)
    find = handler._dangling_finding_tokens(text)
    dangling = [f"[{h}]" for h in chunk] + [f"#{s}" for s in find]
    return JSONResponse({"dangling": dangling})


@router.get("/drafts/{ident}/ref-search")
async def ref_search(request: Request, ident: str, q: str = "") -> JSONResponse:
    """Autocomplete for the inline editor's ``[`` picker: title-search held
    papers, returning the insertable citation token + a display label. Keeps it
    to papers for now (the common authoring need); other kinds can join later."""
    store = get_store(request)
    q = q.strip()
    if len(q) < 2:
        return JSONResponse({"results": []})
    ids = store.find_papers_by_title(kind="paper", q=q, limit=8)
    refs = store.fetch_refs_by_ids(ids)
    results = []
    for rid in ids:
        r = refs.get(rid)
        slug = getattr(r, "slug", None) if r is not None else None
        if not slug:
            continue
        results.append(
            {
                "token": f"[§{slug}]",
                "label": getattr(r, "title", None) or slug,
                "sub": slug,
            }
        )
    return JSONResponse({"results": results})


@router.post("/drafts/{ident}/block")
async def add_block(
    request: Request,
    ident: str,
    after: str = Form(...),
    chunk_kind: str = Form("paragraph"),
) -> JSONResponse:
    """Insert a new empty prose block right after ``after`` (same parent, a
    fractional ``pos`` between it and its next sibling) — the inline editor's
    ``+`` affordance (me694007, slice 2b). Returns
    the new block's handle so the client can hydrate and open it for editing.

    Uses ``DraftHandler.insert_blank_block`` rather than the ``put`` verb: the
    verb rejects empty ``text=`` (an agent-ergonomics guard against blank
    chunks), but "add a blank paragraph then type into it" is exactly the
    human flow here."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    anchor = store.drafts.get_draft_chunk(after)
    if anchor is None or anchor.ref_id != ref.id:
        return JSONResponse(
            {"ok": False, "error": "anchor block not found"}, status_code=404
        )
    kind = chunk_kind if chunk_kind in _EDITABLE_KINDS else "paragraph"
    handler = get_runtime(request).hub.handler_for("draft")
    new = handler.insert_blank_block(ref.id, chunk_kind=kind, after_handle=after)
    return JSONResponse({"ok": True, "handle": new.dc, "dc": new.dc})


@router.post("/drafts/{ident}/block/{handle}/split")
async def split_block(
    request: Request,
    ident: str,
    handle: str,
    before: str = Form(""),
    after: str = Form(""),
) -> JSONResponse:
    """Split one block at the caret (inline editor's Enter): the current chunk
    keeps ``before`` (and its handle, so cross-refs to it survive), a new chunk
    carrying ``after`` lands right after it. Returns the new block's handle so
    the client can open it with the caret at its start."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    chunk = store.drafts.get_draft_chunk(handle)
    if chunk is None or chunk.ref_id != ref.id:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    # Splitting a heading/term yields a paragraph tail; a paragraph/item keeps
    # its kind so a list stays a list.
    tail_kind = (
        chunk.chunk_kind
        if chunk.chunk_kind
        in (
            "paragraph",
            "item",
            "aside",
            "box",
            "callout",
        )
        else "paragraph"
    )
    # base_sha = the sha of the pre-split text this handler read above — a
    # concurrent edit of this chunk between that read and this write raises
    # BadInput instead of silently clobbering it (gr176088). Mirror the
    # edit_text_inline/edit_table_inline conflict shape so the client's XHR
    # handler gets a consistent, machine-readable 409 — any other BadInput
    # (a genuinely bad request) still surfaces via the global handler.
    handler = get_runtime(request).hub.handler_for("draft")
    try:
        new = handler.split_block(
            ref.id,
            chunk.dc,
            before=before,
            after=after,
            tail_kind=tail_kind,
            base_sha=content_sha(chunk.text or ""),
        )
    except BadInput as exc:
        if "changed since you read" in str(exc):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        raise
    return JSONResponse({"ok": True, "handle": new.dc, "dc": new.dc})


@router.post("/drafts/{ident}/block/{handle}/merge-prev")
async def merge_prev_block(
    request: Request,
    ident: str,
    handle: str,
    text: str = Form(""),
) -> JSONResponse:
    """Backspace at the start of a block: append its (current, client-supplied)
    text onto the previous block and retire this one. Covers both cases — an
    empty block just gets deleted (caret lands at the end of the previous), a
    non-empty one merges. ``text`` is the live editor text so unsaved keystrokes
    aren't lost. Returns the previous block's handle + the caret offset (the
    join point). No-ops (rather than corrupting structure) when there's no
    previous block, the previous isn't mergeable prose (a heading), or this
    block has children."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    chunk = store.drafts.get_draft_chunk(handle)
    if chunk is None or chunk.ref_id != ref.id:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    dc = chunk.dc  # a posted legacy base-58 anchor resolves to its dc
    order = store.drafts.reading_order(ref.id)
    idx = next((i for i, c in enumerate(order) if c.dc == dc), None)
    if idx is None or idx == 0:
        return JSONResponse({"ok": True, "noop": True})
    prev = order[idx - 1]
    # Only join text into mergeable prose; an empty block may still fold into a
    # non-prose previous (it's just a delete-and-go-to-end).
    if text != "" and prev.chunk_kind not in _MERGE_KINDS:
        return JSONResponse({"ok": True, "noop": True})
    caret = len(prev.text or "")
    # One atomic store call (gr176088 part 2b) — append onto prev + retire
    # this block happen inside a single transaction, so a conflicting
    # concurrent edit to prev can never land between them and get lost.
    # base_sha = the sha of the prev text this handler read above; a
    # concurrent edit of prev raises BadInput instead of silently
    # clobbering it — mirrored 409 shape, same as split_block above.
    handler = get_runtime(request).hub.handler_for("draft")
    try:
        handler.merge_prev_block(
            ref.id, dc, prev.dc, text, base_sha=content_sha(prev.text or "")
        )
    except BadInput as exc:
        if "changed since you read" in str(exc):
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return JSONResponse({"ok": True, "noop": True})  # childless guard etc.
    return JSONResponse({"ok": True, "handle": prev.dc, "caret": caret})


@router.post("/drafts/{ident}/block/{handle}/delete")
async def delete_block(
    request: Request,
    ident: str,
    handle: str,
    cascade: str = Form(""),
) -> JSONResponse:
    """Retire (soft-delete) a block. ``cascade=1`` removes a heading's whole
    subtree (the client sends it after confirming the section delete); a plain
    block retires on its own. Routed through the ``delete`` verb so retire +
    link-sync stay single-sourced with the MCP/CLI path."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    chunk = store.drafts.get_draft_chunk(handle)
    if chunk is None or chunk.ref_id != ref.id:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    dc = handle_registry.format_handle("draft", chunk.chunk_id, chunk=True)
    args: dict[str, Any] = {"kind": "draft", "id": dc}
    if cascade.strip():
        args["mode"] = "cascade"
    body, is_error = await await_dispatch(request, "delete", args)
    if is_error:
        return JSONResponse({"ok": False, "error": body}, status_code=400)
    return JSONResponse({"ok": True})


#: Old reviewer-menu vocabulary → the unified ledger's persona names
#: (decided fallback): one checker namespace —
#: ``structural``/``deep_review`` are kept as accepted ``persona=`` ALIASES
#: so an old caller (bookmark, script) still works, but every mint now
#: lands under ``structure``/``adversarial`` in ``chunk_review``, never the
#: old names. (Vocabulary-compaction Stage D: this endpoint's wire field
#: was ``lens``; Stage A already renamed the code-internal concept to
#: **persona** — see ``quest/review_fanout.py``.)
_PERSONA_ALIASES: dict[str, str] = {
    "structural": "structure",
    "deep_review": "adversarial",
}


@router.post("/drafts/{ident}/review")
async def review_block(request: Request, ident: str) -> JSONResponse:
    """Runs the incremental review fanout
    (``quest.review_fanout.mint_review_fanout``) over a draft.

    Body ``{persona, dc?, only_dirty?}``:

    - ``persona`` — ``flow``|``cites``|``structure``|``adversarial``|``toc``|
      ``all`` (aliases: ``structural``→``structure``,
      ``deep_review``→``adversarial``). ``all`` mints :data:`ALL_PERSONAS`
      plus :data:`DOC_PERSONAS` when scope is the whole draft
      (``mint_review_fanout`` gates ``doc_personas`` to ``scope is None``, so
      passing them ``dc``-scoped is a no-op). ``toc`` is
      document-altitude-only: 400 if ``dc`` scopes it to a chunk/subtree.
    - ``dc`` — block handle (chunk or heading) narrowing scope to it/its
      subtree (``mint_review_fanout``'s ``scope=``); omitted → whole draft.
    - ``only_dirty`` — pass-through. Default ``True`` whole-draft
      (re-check-outstanding loop), ``False`` when ``dc``-scoped (explicit
      click always re-runs); either overridable.

    Returns the fanout's summary dict as JSON (``parent_id``, ``minted``,
    ``skipped``, ``unsettled_skipped``, ``author_minted``, ``chunks_seen``)
    plus ``ok``."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    persona_raw = str(payload.get("persona") or "").strip()
    persona = _PERSONA_ALIASES.get(persona_raw, persona_raw)
    dc = str(payload.get("dc") or "").strip()
    scope_chunk_id: int | None = None
    if dc:
        chunk = store.drafts.get_draft_chunk(dc)
        if chunk is None or chunk.ref_id != ref.id:
            return JSONResponse(
                {"ok": False, "error": "block not found"}, status_code=404
            )
        scope_chunk_id = chunk.chunk_id
    personas: tuple[str, ...]
    doc_personas: tuple[str, ...]
    if persona == "toc":
        if scope_chunk_id is not None:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "the toc persona is whole-draft only — omit dc",
                },
                status_code=400,
            )
        personas, doc_personas = (), ("toc",)
    elif persona == "all":
        personas, doc_personas = ALL_PERSONAS, DOC_PERSONAS
    elif persona in ALL_PERSONAS:
        personas, doc_personas = (persona,), ()
    else:
        return JSONResponse(
            {"ok": False, "error": f"unknown persona {persona_raw!r}"}, status_code=400
        )
    only_dirty_raw = payload.get("only_dirty")
    only_dirty = (
        (scope_chunk_id is None) if only_dirty_raw is None else bool(only_dirty_raw)
    )
    try:
        summary = mint_review_fanout(
            store,
            ref.id,
            personas=personas,
            doc_personas=doc_personas,
            only_dirty=only_dirty,
            scope=scope_chunk_id,
        )
    except BadInput as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, **summary})


@router.post("/drafts/{ident}/review/retract")
async def retract_review_route(request: Request, ident: str) -> JSONResponse:
    """Un-review one block — deletes
    the ``chunk_review`` row for ``(chunk, checker)`` via
    ``Store.retract_review``, reverting the chunk to "requires review".

    Body ``{dc, checker?}`` — ``checker`` defaults to ``'human'`` (the ✓
    gutter's un-check), but any ledger checker name works (a machine
    persona's row can be retracted the same way). Returns the chunk's fresh
    per-checker status (mirrors ``/human-review``'s response shape) plus
    the whole-draft rollup; a 404 when no such row existed to retract
    (matches this file's not-found convention elsewhere)."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    handle = str(payload.get("dc") or payload.get("handle") or "")
    chunk = store.drafts.get_draft_chunk(handle) if handle else None
    if chunk is None or chunk.ref_id != ref.id:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    checker = str(payload.get("checker") or "human")
    # Existence is read first (the verb answers a missing row with a plain
    # message, not an error) so "nothing to retract" stays a 404; the delete
    # itself goes through the edit verb — the same write path MCP agents use.
    if not any(
        e.checker == checker
        for e in store.drafts.review_status_for_chunk(chunk.chunk_id)
    ):
        return JSONResponse(
            {"ok": False, "error": f"no {checker!r} review to retract on {handle}"},
            status_code=404,
        )
    body, is_error = await await_dispatch(
        request,
        "edit",
        {"kind": "draft", "id": chunk.dc, "review": checker, "verdict": "retract"},
    )
    if is_error:
        return JSONResponse({"ok": False, "error": body}, status_code=400)
    status = store.drafts.review_status_for_chunk(chunk.chunk_id)
    return JSONResponse(
        {
            "ok": True,
            "review": _review_json(store, chunk, status),
            "rollup": _rollup_json(store, ref.id),
        }
    )


def _backfill_chunk_json(result: ChunkBackfill) -> dict[str, Any]:
    """JSON-safe per-chunk preview/result for the "convert to living cites"
    route (dry-run ``plan_chunk`` or applied ``apply_chunk``) — one entry
    per cite-group plan plus the chunk-level rollup counts."""
    return {
        "chunk_id": result.chunk_id,
        "n_claims": result.n_claims,
        "n_unbacked": result.n_unbacked,
        "rewritten_text": result.rewritten_text,
        "groups": [
            {
                "handles": p.group.handles,
                "action": p.action,
                "hub_ref_id": p.hub_ref_id,
                "note": p.note,
            }
            for p in result.plans
        ],
    }


@router.post("/drafts/{ident}/cites/convert")
async def convert_cites_route(request: Request, ident: str) -> JSONResponse:
    """Convert to living cites — a
    web wrapper over ``taproot/backfill.py``'s ``plan_chunk``/``apply_chunk``:
    rewrites legacy ``[pc<id>]``/``[pa<id>]`` paper cites onto claim-hub
    cites (``[fi<hub>]``).

    Body ``{dc, dry_run?}``: ``dc`` names either a single body chunk, or a
    heading whose whole subtree converts (``Store.review_subtree_chunk_ids``
    — item 1's subtree walk, reused here). ``dry_run`` defaults ``True``
    (preview only, nothing written); ``dry_run=False`` applies. A chunk with
    no pc/pa cite groups (headings, most chunks in a subtree walk) reports
    an empty ``groups`` list, not an error.

    Apply rewrites through ``apply_chunk``'s own ``draft_handler.edit`` (the
    normal edit door — never a raw ``UPDATE``), so each rewritten chunk's
    ``content_sha`` bumps and every checker's approval on it goes stale by
    construction (the acceptance criterion) — the same guarantee any other
    draft edit gives the review ledger."""
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "bad request body"}, status_code=400)
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    dc = str(payload.get("dc") or "").strip()
    chunk = store.drafts.get_draft_chunk(dc) if dc else None
    if chunk is None or chunk.ref_id != ref.id:
        return JSONResponse({"ok": False, "error": "block not found"}, status_code=404)
    dry_run_raw = payload.get("dry_run")
    dry_run = True if dry_run_raw is None else bool(dry_run_raw)
    targets = (
        store.drafts.review_subtree_chunk_ids(ref.id, chunk.chunk_id)
        if chunk.chunk_kind == "heading"
        else [chunk.chunk_id]
    )
    runtime = get_runtime(request)
    embedder = getattr(getattr(runtime, "hub", None), "embedder", None)
    results: list[dict[str, Any]] = []
    if dry_run:
        for cid in targets:
            try:
                plan = plan_chunk(
                    store,
                    embedder,
                    cid,
                    extract_fn=_backfill_extract_claim,
                    block_fn=_backfill_block,
                    judge_fn=_backfill_dedup_judge,
                    merge_confirm_fn=_backfill_merge_confirm,
                    verify_batch_fn=_backfill_verify_atoms,
                    qualify_fn=_backfill_qualify,
                )
                results.append(_backfill_chunk_json(plan))
            except BadInput:
                continue  # not a live draft body chunk (e.g. a table/figure)
    else:
        handler = runtime.hub.handler_for("draft")
        for cid in targets:
            try:
                applied = apply_chunk(
                    store,
                    embedder,
                    handler,
                    cid,
                    extract_fn=_backfill_extract_claim,
                    block_fn=_backfill_block,
                    judge_fn=_backfill_dedup_judge,
                    merge_confirm_fn=_backfill_merge_confirm,
                    verify_batch_fn=_backfill_verify_atoms,
                    qualify_fn=_backfill_qualify,
                )
                results.append(_backfill_chunk_json(applied))
            except BadInput:
                continue
    return JSONResponse({"ok": True, "dry_run": dry_run, "chunks": results})


@router.post("/drafts/{ident}/authoring")
async def set_authoring(
    request: Request, ident: str, enabled: str = Form("0")
) -> Response:
    """Per-document auto-author toggle (3e): when ON, the grounded review
    personas (cites/structure) EDIT the draft instead of only filing findings.
    Writes draft.meta.authoring_enabled. Default OFF."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    back = f"/drafts/{ident}"
    if ref is None:
        return RedirectResponse(url=back, status_code=303)
    on = enabled.strip().lower() in ("1", "true", "on", "yes")
    store.stamp_ref_meta(ref.id, {"authoring_enabled": on})
    return RedirectResponse(url=back, status_code=303)


@router.post("/drafts/{ident}/fork")
async def fork_draft_route(
    request: Request,
    ident: str,
    project: str = Form(...),
    title: str = Form(""),
) -> Response:
    """Duplicate this draft (Phase-1 fork) — deep-copy every chunk + its
    links into a NEW draft bound to ``project`` (a fresh project's name, or a
    ``todo:N`` for an existing draft-less one). The web twin of
    ``put(kind='draft', copy_of=<slug>, project=<name>)``; the source is
    untouched and the copy starts fully unreviewed. Lands on the new copy's
    reader (or the /drafts list if the new slug can't be parsed back)."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url="/drafts", status_code=303)
    project = project.strip()
    if not project:
        return RedirectResponse(url=f"/drafts/{ident}", status_code=303)
    payload: dict[str, Any] = {
        "kind": "draft",
        "copy_of": ref.slug or ref.id,
        "project": project,
    }
    if title.strip():
        payload["title"] = title.strip()
    body, is_error = await await_dispatch(request, "put", payload)
    if is_error:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "active_tab": "drafts",
                "title": "Duplicate draft error",
                "detail": body,
                "status": 400,
            },
            status_code=400,
        )
    # _fork's ack: "forked draft '<src>' → '<new_slug>' (ref N); …".
    m = re.search(r"→ '([^']+)'", body)
    dest = m.group(1) if m else None
    return RedirectResponse(
        url=f"/drafts/{dest}" if dest else "/drafts", status_code=303
    )


@router.post("/drafts/{ident}/workspace")
async def set_workspace(
    request: Request,
    ident: str,
    doctype: str | None = Form(None),
    brief: str | None = Form(None),
    voice: str | None = Form(None),
) -> Response:
    """Set the draft's genre (``doc_type``), project context (``brief``), and/or
    standing voice/style (``voice``) after creation — the gap for *imported*
    drafts, which never went through the ``/drafts/new`` genre picker (so the
    per-heading ``style ▾`` picker stays empty and the planner has no
    ``## Project context`` / ``## Voice & style``). Writes
    ``meta.workspace.{doc_type,brief,voice}`` on both the draft and its owning
    project (see :func:`_workspace_targets`).

    **Partial update**: a field whose param is ``None`` (not present in the
    posted form) is left UNCHANGED — this lets the smartdraft reader's
    separate "genre ▾" (doctype+brief) and "style ▾" (voice) popovers each
    post just their own field without clobbering the other. A field posted
    as the empty string clears that key. Unknown genres are rejected."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    back = f"/drafts/{ident}"
    if ref is None:
        return RedirectResponse(url=back, status_code=303)
    doctype = doctype.strip() if doctype is not None else None
    brief = brief.strip() if brief is not None else None
    voice = voice.strip() if voice is not None else None
    if doctype and doctype not in _DOC_TYPE_BRIEF:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "title": "Genre error",
                "status": 400,
                "detail": f"unknown genre {doctype!r}",
            },
            status_code=400,
        )
    for rid in _workspace_targets(store, ref):
        with store.pool.connection() as conn:
            row = conn.execute(
                "SELECT meta FROM refs WHERE ref_id = %s", (rid,)
            ).fetchone()
        meta = (row[0] if row else None) or {}
        ws = dict(meta.get("workspace") or {})
        if doctype is not None:
            if doctype:
                ws["doc_type"] = doctype
            else:
                ws.pop("doc_type", None)
        if brief is not None:
            if brief:
                ws["brief"] = brief
            else:
                ws.pop("brief", None)
        if voice is not None:
            if voice:
                ws["voice"] = voice
            else:
                ws.pop("voice", None)
        store.stamp_ref_meta(rid, {"workspace": ws})
    return RedirectResponse(url=back, status_code=303)


@router.post("/drafts/{ident}/authors")
async def set_authors(
    request: Request,
    ident: str,
    authors: str = Form(""),
) -> Response:
    """Set the draft's byline from the reader — the web twin of the
    ``edit(kind='draft', authors=…)`` MCP verb. One author per line,
    ``Name | Affiliation | ROR`` (affiliation + ROR optional). **Replaces**
    the whole byline; an empty box clears it. Stores to the draft's
    first-class ``authors`` column (affiliation/ROR preserved via
    :func:`to_author_dicts`)."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    back = f"/drafts/{ident}"
    if ref is None:
        return RedirectResponse(url=back, status_code=303)
    entries = to_author_dicts(_parse_author_lines(authors))
    store.update_paper_fields(ref.id, authors=entries, source="web-edit")
    return RedirectResponse(url=back, status_code=303)


@router.post("/drafts/{ident}/title")
async def set_title(
    request: Request,
    ident: str,
    title: str = Form(...),
) -> JSONResponse:
    """Rename the draft from the reader header — the web twin of
    ``edit(kind='draft', title=…)``. Writes ``refs.title`` AND the title
    heading chunk in one transaction (``store.drafts.set_draft_title``) so the name
    in search results can't drift from the one in the document.

    Speaks JSON (not the 303-redirect the older meta forms use): the header
    lives OUTSIDE ``#sd-content``, so smartdraft's in-place refresh doesn't
    repaint it — the caller patches the ``<h1>`` from this response instead.
    A blank title is a 422 (``BadInput``), not a silent no-op."""
    store = get_store(request)
    ref = _draft_ref(store, ident)
    if ref is None:
        return JSONResponse({"ok": False, "error": "draft not found"}, status_code=404)
    if not title.strip():
        return JSONResponse(
            {"ok": False, "error": "a draft title can't be blank"}, status_code=422
        )
    old = ref.title or ""
    body, is_error = await await_dispatch(
        request, "edit", {"kind": "draft", "id": ref.slug or ref.id, "title": title}
    )
    if is_error:
        # The lookup above is not in the write transaction, so a concurrent
        # delete between the two lands here — 404 like the miss above, not 422.
        if _draft_ref(store, ident) is None:
            return JSONResponse(
                {"ok": False, "error": "draft not found"}, status_code=404
            )
        return JSONResponse({"ok": False, "error": body}, status_code=422)
    # Belt-and-braces, matching the other smartdraft write route: the heading is
    # edited IN PLACE, which `_cache_version`'s content digest now covers, so
    # this only saves the losing side of a race with a concurrent render.
    # Lazy import: `precis_web.smartdraft` reaches back into this module.
    from precis_web import smartdraft as _smartdraft

    _smartdraft.invalidate(ref.id)
    return JSONResponse(
        {
            "ok": True,
            "title": title.strip(),
            "old": old,
            # the verb flags a missing title heading in its reply body
            "heading_synced": "no title heading" not in body,
        }
    )


@router.post("/drafts/{ident}/figure")
async def add_figure(
    request: Request,
    ident: str,
    handle: str = Form(...),
    caption: str = Form(...),
    origin: str = Form(...),
    file: UploadFile = File(...),
    publisher: str = Form(""),
    permission_id: str = Form(""),
    status: str = Form(""),
    requested_at: str = Form(""),
    granted_at: str = Form(""),
    expires_at: str = Form(""),
    scope: str = Form(""),
    required_credit: str = Form(""),
    source_paper: str = Form(""),
) -> Response:
    """Upload an image as a figure chunk inserted after ``handle``. Bytes
    are base64'd and routed through the ``put`` verb so the
    DraftHandler's figure validation (caption / origin / third-party needs
    permission) is single-sourced with the MCP surface. A ``third_party``
    figure's permission paper-trail comes from the inline form fields."""
    back = f"/drafts/{ident}?focus={handle}"
    data = await file.read()
    if not data:
        return RedirectResponse(url=back, status_code=303)
    args: dict[str, Any] = {
        "kind": "draft",
        "id": ident,
        "chunk_kind": "figure",
        "text": caption,
        "image": base64.b64encode(data).decode(),
        "origin": origin,
        "at": {"after": handle},
    }
    if file.content_type:
        args["mime"] = file.content_type
    if origin == "third_party":
        perm = {
            k: v.strip()
            for k, v in {
                "publisher": publisher,
                "permission_id": permission_id,
                "status": status,
                "requested_at": requested_at,
                "granted_at": granted_at,
                "expires_at": expires_at,
                "scope": scope,
                "required_credit": required_credit,
                "source_paper": source_paper,
            }.items()
            if v.strip()
        }
        if perm:
            args["permission"] = perm
    return await redirect_or_error(
        request, "put", args, redirect=back, error_title="Add figure error"
    )


@router.post("/drafts/{ident}/figure/{handle}/permission")
async def edit_figure_permission(
    request: Request,
    ident: str,
    handle: str,
    origin: str = Form("third_party"),
    publisher: str = Form(""),
    permission_id: str = Form(""),
    status: str = Form(""),
    requested_at: str = Form(""),
    granted_at: str = Form(""),
    expires_at: str = Form(""),
    scope: str = Form(""),
    required_credit: str = Form(""),
    source_paper: str = Form(""),
) -> Response:
    """Edit an existing figure's provenance — the click-to-edit
    behind the clearance badge. Routes through the ``edit`` verb so figure
    validation stays single-sourced; only ``meta.figure`` changes (caption
    and image bytes are untouched)."""
    back = f"/drafts/{ident}?focus={handle}"
    store = get_store(request)
    dc_handle = _chunk_handle(store, handle)
    if dc_handle is None:
        return RedirectResponse(url=back, status_code=303)
    args: dict[str, Any] = {"kind": "draft", "id": dc_handle, "origin": origin}
    if origin == "third_party":
        args["permission"] = {
            k: v.strip()
            for k, v in {
                "publisher": publisher,
                "permission_id": permission_id,
                "status": status,
                "requested_at": requested_at,
                "granted_at": granted_at,
                "expires_at": expires_at,
                "scope": scope,
                "required_credit": required_credit,
                "source_paper": source_paper,
            }.items()
            if v.strip()
        }
    return await redirect_or_error(
        request, "edit", args, redirect=back, error_title="Edit permission error"
    )


@router.post("/drafts/{ident}/figure/{handle}/draw")
async def create_figure_drawing(request: Request, ident: str, handle: str) -> Response:
    """Turn an asset-less figure into an editable SVG canvas (the
    ``canvas`` medium): mint a ``kind='figure'`` seeded from the caption,
    parented on the draft's project, wire the ``has-figure`` link (chunk→ref),
    and drop the user into the ``/figure`` editor. Idempotent — a figure that
    already has a linked canvas just redirects into it."""
    store = get_store(request)
    runtime = get_runtime(request)
    back = f"/drafts/{ident}?focus={handle}"
    ref = _draft_ref(store, ident)
    if ref is None:
        return RedirectResponse(url=back, status_code=303)
    chunk = store.drafts.get_draft_chunk(handle)
    if (
        chunk is None
        or chunk.ref_id != ref.id
        or chunk.retired
        or chunk.chunk_kind != "figure"
    ):
        return RedirectResponse(url=back, status_code=303)

    # Already drawn-with: jump straight into the existing canvas.
    existing = store.drafts.figure_canvas_ref(chunk.chunk_id)
    if existing is not None:
        cref = store.get_ref(kind="figure", id=existing)
        if cref is not None and cref.slug:
            return RedirectResponse(url=f"/figure/{cref.slug}", status_code=303)

    caption = ((chunk.text or "").splitlines() or ["Figure"])[0].strip() or "Figure"
    # Deterministic, unique, slug-safe: the draft ident + the chunk's dc handle.
    slug = f"{ident}-{chunk.dc}".lower()
    args: dict[str, Any] = {"kind": "figure", "id": slug, "title": caption[:120]}
    project = _project_id(store, ref.id)
    if project is not None:
        args["project"] = project

    # Mint the canvas. If the slug already exists (a prior half-done attempt),
    # adopt it rather than failing — the link below is what actually matters.
    runtime.dispatch_with_status("put", args)
    canvas = store.get_ref(kind="figure", id=slug)
    if canvas is None:
        # Genuine failure (not a pre-existing slug) — surface it as the reader
        # error banner would for any other verb.
        return await redirect_or_error(
            request, "put", args, redirect=back, error_title="Create drawing error"
        )
    store.drafts.link_figure_canvas(chunk.chunk_id, canvas.id)
    return RedirectResponse(url=f"/figure/{slug}", status_code=303)


@router.post("/drafts/{ident}/figure/{handle}/refresh")
async def refresh_figure_data_package(
    request: Request, ident: str, handle: str
) -> Response:
    """Re-mint a data-package figure (``precis quest figure``) in place: re-
    render it off its source ref (a quest's Pareto frontier / a pathway's
    energy profile) and swap the blob + ``meta.figure.data_package``
    snapshot atomically — same chunk, same position. Gated on
    :func:`~precis.export._data_package.collect_entry` finding a schema-1
    snapshot on the chunk — the single source of "is this a data-package
    figure", shared with the export appendix that reads the same snapshot."""
    back = f"/drafts/{ident}?focus={handle}"
    store = get_store(request)

    def _error(title: str, detail: str, status: int) -> Response:
        return templates.TemplateResponse(
            request,
            "error.html.j2",
            {
                "active_tab": "drafts",
                "title": title,
                "status": status,
                "detail": detail,
            },
            status_code=status,
        )

    ref = _draft_ref(store, ident)
    if ref is None:
        return _error("Draft not found", f"no draft {ident!r}", 404)
    chunk = store.drafts.get_draft_chunk(handle)
    if chunk is None or chunk.chunk_kind != "figure":
        return _error(
            "Figure not found", f"no figure chunk {handle!r} in this draft", 404
        )
    recipe = store.drafts.figure_render_recipe(chunk.chunk_id)
    if recipe is not None and recipe.get("kind") in ("pathway_profile", "quest_pareto"):
        from precis.render.figure import render_figure_chunk

        outcome = await asyncio.to_thread(render_figure_chunk, store, chunk.chunk_id)
        if not outcome.ok:
            return _error("Refresh failed", outcome.detail or str(outcome.error), 409)
        store.drafts.clear_render_pending(chunk.chunk_id)
        return RedirectResponse(url=back, status_code=303)
    snapshot = collect_entry(chunk)
    if snapshot is None:
        return _error(
            "Nothing to refresh",
            f"{handle} carries no data-package snapshot to re-render from",
            400,
        )
    src = snapshot.get("source") or {}
    kind = src.get("kind")
    # Explicit allowlist: dispatch (and the get_ref below) must never run
    # off an unexpected kind — a corrupted/hand-edited snapshot could
    # otherwise resolve an unrelated ref and hand it to the wrong renderer.
    if kind not in ("quest", "pathway") or not str(src.get("ref_id", "")).isdigit():
        return _error(
            "Bad snapshot source",
            f"{handle}'s data-package snapshot names no refreshable "
            "quest/pathway source",
            400,
        )
    target = store.get_ref(kind=kind, id=int(src["ref_id"]))
    if target is None:
        source_name = src.get("handle") or src.get("ref_id")
        return _error(
            "Source gone",
            f"the {kind} {source_name} this figure was minted from no longer exists",
            404,
        )

    # matplotlib is heavy — import lazily so it never loads at web start.
    from precis.quest.figures import pathway_profile_figure, quest_pareto_figure

    renderer = quest_pareto_figure if kind == "quest" else pathway_profile_figure
    try:
        # Rendering is CPU-heavy (matplotlib) — off the event loop.
        png, new_snapshot = await asyncio.to_thread(renderer, store, target)
    except ValueError as exc:
        return _error("Refresh failed", str(exc), 409)

    # Direct on purpose: the refreshed PNG and the data-package stamp must land
    # in one transaction, and no verb takes rendered bytes.
    with store.tx() as conn:
        store.drafts.upsert_chunk_blob(chunk.chunk_id, png, "image/png", conn=conn)
        store.drafts.stamp_figure_data_package(chunk.chunk_id, new_snapshot, conn=conn)
    return RedirectResponse(url=back, status_code=303)


@router.get("/c/{handle}")
async def goto_chunk(request: Request, handle: str) -> Response:
    """Resolve a handle → redirect to where it lives. A draft chunk
    (``dc<id>`` / ``¶<base58>``) lands in the draft reader anchored at the
    chunk; any **other** chunk handle (``pc<id>`` paper, ``mc``/``lc``/…)
    redirects through the ``/r/<kind>/<id>`` resolver at that chunk (e.g. a
    paper → its PDF page); and a **record** handle (``qu459585``,
    ``me5``, ``td12`` …) redirects through ``/r`` too, so ``/c/<handle>``
    is the one short-link shape every universal handle resolves through
    (gr484947). The click target of every ``¶``/``§`` anchor.
    A record-shaped opaque token reaches its chunk when the universal
    record lookup misses.

    Nothing is threaded onto the redirect target — a workbench pane asks
    for chrome-less HTML with an ``HX-Request`` header that survives this
    303, so the pane bit rides the request, not the URL (same contract as
    the ``/r`` resolver)."""
    store = get_store(request)
    # The ONE short-code resolver (universal-first precedence, gr693825):
    # a live decimal handle — record or chunk — outranks the retired
    # opaque mint, so a legacy mint colliding with the decimal grammar
    # (``Pc1234`` ≈ ``pc<chunk_id>``) can never outrank the live handle.
    target = store.drafts.resolve_chunk_token(handle)
    if isinstance(target, DraftChunk) and target.kind == "draft":
        ref = store.get_ref(kind="draft", id=int(target.ref_id))
        ident = ref.slug if ref and ref.slug else target.ref_id
        # The sole draft reader is /smartdraft; focus by the chunk's
        # dc<id> handle (its query-param anchor scheme).
        return RedirectResponse(
            url=f"/smartdraft/{ident}?focus={target.dc}",
            status_code=303,
        )
    if target is not None:
        # A record (``qu459585``, ``me5`` …) or a non-draft chunk
        # (``pc<id>`` paper, ``mc``/``lc``/…) — ``/r`` does the
        # kind-specific landing; a paper chunk carries an ord that maps
        # to its PDF page.
        url = f"/r/{target.kind}/{target.ref_id}"
        if target.kind == "paper" and target.chunk_ord is not None:
            url += f"?chunk={target.chunk_ord}"
        return RedirectResponse(url=url, status_code=303)
    # Lax fallback for a code prefix that disagrees with the owning
    # ref's kind (``dc<N>`` on a paper chunk — resolve_handle's
    # kind-match guard refuses it, universal_chunk reports the true
    # kind).
    uc = store.drafts.universal_chunk(handle)
    if uc is not None:
        # paper chunks carry an ord the /r resolver maps to a PDF page;
        # other kinds just land on the record.
        query = (
            f"?chunk={uc['ord']}"
            if uc["kind"] == "paper" and uc["ord"] is not None
            else ""
        )
        return RedirectResponse(
            url=f"/r/{uc['kind']}/{uc['ref_id']}{query}",
            status_code=303,
        )
    return templates.TemplateResponse(
        request,
        "error.html.j2",
        {
            "active_tab": "drafts",
            "title": "Chunk not found",
            "status": 404,
            "detail": f"no chunk {handle}",
        },
        status_code=404,
    )


@router.get("/preview/chunk/{handle}", response_class=HTMLResponse)
async def preview_chunk(request: Request, handle: str) -> HTMLResponse:
    """Hover-popover fragment for a chunk anchor (``¶``/``§``) — peer of the
    ``/preview/{kind}/{id}`` route, reusing the same popover template.
    A record-shaped opaque token tries the record preview first. Otherwise
    resolves a draft chunk or a universal chunk handle (``pc<id>`` paper,
    ``mc``/``lc``/…) so a chunk citation hovers to its quote. A dangling
    handle degrades to a 'missing' card."""
    store = get_store(request)
    # The ONE short-code resolver (universal-first precedence, gr693825) —
    # same winner /c/<handle> picks: a live decimal handle outranks the
    # retired opaque mint, so a legacy ``Pc1234`` mint can never shadow
    # the live ``pc1234`` chunk's quote.
    target = store.drafts.resolve_chunk_token(handle)
    chunk: DraftChunk | None = None
    if isinstance(target, DraftChunk):
        chunk = target
        src_kind, text, ref_id = chunk.kind, chunk.text, chunk.ref_id
    elif target is not None and getattr(target, "chunk_id", None) is None:
        # A record winner (``me5``, ``qu459585`` …) — the kind-specific
        # preview card.
        selector = (
            str(target.chunk_ord)
            if getattr(target, "chunk_ord", None) is not None
            else None
        )
        return await preview(request, target.kind, str(target.ref_id), selector)
    else:
        # A live non-draft chunk won (ResolvedHandle) or nothing claimed
        # the token — ``universal_chunk`` fetches the winner's quote (by
        # its resolved chunk_id, so a supersede redirect still lands) and
        # stays the lax fallback for a code prefix that disagrees with
        # the owning ref's kind.
        chunk_id = getattr(target, "chunk_id", None) if target is not None else None
        if chunk_id is not None:
            canon = handle_registry.format_handle(target.kind, chunk_id, chunk=True)
            uc = store.drafts.universal_chunk(canon)
        else:
            uc = store.drafts.universal_chunk(handle)
        if uc is None:
            return templates.TemplateResponse(
                request,
                "preview/popover.html.j2",
                {"kind": "chunk", "label": handle, "missing": True},
            )
        src_kind, text, ref_id = uc["kind"], uc["text"], uc["ref_id"]

    # For a paper-family chunk ([pc…]), lead with the shared identity header
    # of the source it points at (year · title / venue · first … last) — the
    # same ``_paper_head`` block every other preview surface uses — instead of
    # the machine handle. The chunk text follows as the quote. A chunk we can
    # quote is by definition held, so the header reads sky. Non-paper chunks
    # (a draft ¶) carry no ``head`` and fall back to the plain quote card.
    head = None
    if src_kind in PAPER_IDENT_KINDS:
        ref = store.fetch_refs_by_ids([ref_id]).get(ref_id)
        if ref is not None:
            head = paper_head(ref, held=True)

    # Show the chunk's verbatim text (≤ ~20 lines) as the quote — the
    # "what does <handle> actually say?" a hover should answer.
    text = text or ""
    lines = text.splitlines()
    quote = "\n".join(lines[:20]) + ("\n…" if len(lines) > 20 else "")
    if len(quote) > 1600:
        quote = quote[:1600].rstrip() + "…"
    # A manufacturing part hovers its attribute bag — MPN /
    # manufacturer / datasheet / callout — from its ``term`` leaf's meta, so a
    # ``[[dc…]]`` part reference in prose shows the rich card. Absent for a
    # patent part / glossary term (empty bag) — the plain quote renders.
    part_meta = chunk.meta if chunk is not None else {}
    return templates.TemplateResponse(
        request,
        "preview/popover.html.j2",
        {
            # Friendly source-kind label ("paper"/"draft"), not the raw
            # chunk_kind ("paragraph") the maintainer flagged as noise.
            "kind": src_kind,
            "label": handle,
            "ref_id": "",  # drop the "#pc…" machine line for chunk hovers
            "head": head,
            "quote": quote.strip() or "(empty)",
            "chunk_label": "",
            "body_preview": "",
            "deleted": False,
            "missing": False,
            "manufacturer": (part_meta or {}).get("manufacturer"),
            "mpn": (part_meta or {}).get("mpn"),
            "datasheet_url": (part_meta or {}).get("url"),
            "callout": (part_meta or {}).get("callout"),
        },
    )
